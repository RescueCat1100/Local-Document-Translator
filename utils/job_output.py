"""Private job storage, DOCX verification and atomic publication."""
import hashlib
import json
import os
import re
import shutil
import traceback
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4
from zipfile import ZipFile

from docx import Document
from docx.oxml.ns import qn

READY = {"completed", "completed_with_warnings"}
REPORTS = {"failed_translations", "formatting_report", "validation_report", "conversion_report", "terminology_report", "error"}


def _now():
    return datetime.now(timezone.utc).isoformat()


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as file:
        for block in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def atomic_json(path, data):
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2)
        for attempt in range(6):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == 5:
                    raise
                sleep(0.025 * (attempt + 1))
    finally:
        tmp.unlink(missing_ok=True)


def _display_name(value):
    # Never use client-provided filenames as storage paths.
    value = str(value).replace("\\", "/").rsplit("/", 1)[-1]
    value = re.sub(r'[\x00-\x1f\x7f<>:"/\\|?*]', "_", value).strip(" .")
    return value or "document.docx"


def _paragraph_texts(doc, replacements=None):
    """Visible Word text projection; ignores formatting, preserves tab/break order."""
    replacements = replacements or {}
    text_tag = qn("w:t")
    breaks = {qn("w:br"), qn("w:cr")}
    tab = qn("w:tab")
    def collect(node):
        if node in replacements:
            return replacements[node]
        if node.tag == text_tag:
            return node.text or ""
        if node.tag in breaks:
            return "\n"
        if node.tag == tab and node.getparent().tag == qn("w:r"):
            return "\t"
        return "".join(collect(child) for child in node)
    return [collect(p) for p in doc.element.body.xpath(".//w:p")]


def expected_body_texts(processor, translations):
    """Build expected paragraph text BEFORE V3 injects or removes runs."""
    if len(processor.segments) != len(translations):
        raise ValueError("Translation count mismatch")
    replacements = {}
    for segment, translation in zip(processor.segments, translations):
        if not isinstance(translation, str) or not translation.strip():
            raise ValueError("Empty or invalid translation")
        if translation.strip() == segment.text.strip():
            continue
        leading = re.match(r"\s*", segment.text).group()
        trailing = re.search(r"\s*$", segment.text).group()
        # python-docx normalizes carriage returns to line breaks.
        target = (leading + translation.strip() + trailing).replace("\r", "\n")
        for i, run in enumerate(segment.runs):
            if run._r in replacements:
                raise ValueError("Overlapping extracted text runs")
            replacements[run._r] = target if i == 0 else ""
    return _paragraph_texts(processor.doc, replacements)


def verify_docx(path, expected_texts):
    path = Path(path)
    with ZipFile(path) as package:
        if package.testzip() is not None:
            raise ValueError("Corrupt DOCX ZIP member")
        if not {"[Content_Types].xml", "_rels/.rels"}.issubset(package.namelist()):
            raise ValueError("Missing DOCX package components")
    reopened = Document(path)
    actual = _paragraph_texts(reopened)
    if actual != expected_texts:
        raise ValueError("Saved DOCX body text differs from expected translations")
    return {"size_bytes": path.stat().st_size, "sha256": sha256_file(path),
            "body_paragraphs_verified": len(actual)}


class JobOutput:
    def __init__(self, jobs_root, original_name, source_lang, target_lang):
        if not re.fullmatch(r"[a-z]{2,3}", target_lang):
            raise ValueError("Invalid target language code")
        original_name = _display_name(original_name)
        extension = Path(original_name).suffix.lower()
        if extension not in {".docx", ".pdf"}:
            raise ValueError("Unsupported file format")
        self.job_id = uuid4().hex
        self.root = Path(jobs_root) / self.job_id
        self.root.mkdir(parents=True, exist_ok=False)
        for name in ("input", "result", "reports"):
            (self.root / name).mkdir()
        self.source_path = self.root / "input" / ("source" + extension)
        self.result_path = self.root / "result" / "translated.docx"
        self.stage_path = self.root / "result" / ".translated.tmp.docx"
        self.manifest_path = self.root / "manifest.json"
        self.manifest = {
            "schema_version": 1, "job_id": self.job_id, "status": "pending",
            "created_at": _now(), "updated_at": _now(),
            "original_name": original_name, "document_type": extension[1:], "output_type": "docx",
            "source_lang": source_lang,
            "target_lang": target_lang, "result": None,
            "stage": "pending",
            "progress": {"phase": "pending", "completed": None, "total": None,
                         "unit": None, "overall_percent": 0.0},
        }
        self.download_name = f"{Path(original_name).stem}_{target_lang}.docx"
        self.update()

    def update(self, **fields):
        # Commit the on-disk state before changing the in-memory state.
        manifest = {**self.manifest, **fields, "updated_at": _now()}
        atomic_json(self.manifest_path, manifest)
        self.manifest = manifest

    def snapshot_input(self, path):
        shutil.copyfile(path, self.source_path)
        self.update(input_size_bytes=self.source_path.stat().st_size,
                    input_sha256=sha256_file(self.source_path))

    def write_report(self, name, data):
        if name not in REPORTS:
            raise ValueError("Unknown report type")
        atomic_json(self.root / "reports" / f"{name}.json", data)

    def publish(self, processor, expected_texts, warnings):
        # Same filesystem: rename only after verification, publish status last.
        processor.save(self.stage_path)
        metadata = verify_docx(self.stage_path, expected_texts)
        os.replace(self.stage_path, self.result_path)
        self.update(status="completed_with_warnings" if warnings else "completed",
                    stage="finished", warnings=warnings, finished_at=_now(),
                    progress={"phase": "finished", "completed": None, "total": None,
                              "unit": None, "overall_percent": 100.0},
                    result={"filename": self.result_path.name,
                            "download_name": self.download_name, **metadata})
        return self.result_path

    def cancel(self):
        self.stage_path.unlink(missing_ok=True)
        self.result_path.unlink(missing_ok=True)
        self.update(status="cancelled", stage="finished", result=None,
                    finished_at=_now())

    def fail(self, error, *, public_message=None):
        # Do not leave a downloadable result for a failed job.
        self.stage_path.unlink(missing_ok=True)
        self.result_path.unlink(missing_ok=True)
        self.update(status="failed", result=None, finished_at=_now(),
                    failed_stage=self.manifest.get("stage"), stage="finished",
                    error=public_message or "Translation could not be completed.")
        self.write_report("error", {"type": type(error).__name__,
                                     "message": str(error),
                                     "traceback": traceback.format_exc()})



class JobProgress:
    """Single-worker progress writer; persist stage transitions and throttle counters."""
    RANGES = {
        ("extraction", "converting"): (0, 5),
        ("extraction", "extracting"): (0, 8),
        ("translation", "paragraphs"): (8, 78),
        ("validation", "validating"): (78, 82),
        ("formatting", "planning"): (82, 85),
        ("formatting", "anchors"): (85, 92),
        ("formatting", "reconstruction"): (92, 95),
        ("verification", "verifying"): (95, 99),
    }

    def __init__(self, job, interval=0.5):
        self.job = job
        self.interval = max(0.0, float(interval))
        self.last_write = float("-inf")

    def report(self, stage, phase, completed=None, total=None, unit=None, *, cache=None):
        if self.job.manifest["status"] != "processing":
            raise RuntimeError("Progress requires a processing job")
        low, high = self.RANGES[stage, phase]
        if (completed is None) != (total is None):
            raise ValueError("Both progress counts must be supplied together")
        if total is not None and not (0 <= completed <= total):
            raise ValueError("Invalid progress counts")
        fraction = 0 if total is None else (completed / total if total else 1)
        previous = self.job.manifest.get("progress", {})
        overall = max(previous.get("overall_percent", 0), low + (high-low)*fraction)
        now = monotonic()
        changed = (stage != self.job.manifest.get("stage") or phase != previous.get("phase")
                   or total != previous.get("total") or unit != previous.get("unit"))
        finished = total is not None and completed == total
        if not changed and not finished and now-self.last_write < self.interval:
            return
        fields = {"stage": stage, "progress": {"phase": phase, "completed": completed,
                  "total": total, "unit": unit, "overall_percent": round(overall, 2)}}
        if cache is not None:
            fields["cache"] = {"hits": cache.hits, "misses": cache.misses}
        self.job.update(**fields)
        self.last_write = now

def get_download_path(jobs_root, job_id):
    """Resolve a finished result. Future web route must authorize the caller first."""
    if not isinstance(job_id, str) or not re.fullmatch(r"[0-9a-f]{32}", job_id):
        raise ValueError("Invalid job ID")
    root = Path(jobs_root) / job_id
    with (root / "manifest.json").open(encoding="utf-8") as file:
        manifest = json.load(file)
    if manifest.get("job_id") != job_id or manifest.get("status") not in READY:
        raise ValueError("Job is not ready for download")
    result = manifest.get("result") or {}
    # Preserve access to verified PDF outputs produced by previous versions.
    kind = manifest.get("output_type", manifest.get("document_type", "docx"))
    if kind not in {"docx", "pdf"}:
        raise ValueError("Unsupported manifest document type")
    path = root / "result" / f"translated.{kind}"
    if (result.get("filename") != path.name or not path.is_file()
            or path.stat().st_size != result.get("size_bytes")
            or sha256_file(path) != result.get("sha256")):
        raise ValueError("Result file missing or changed")
    return path, result["download_name"]
