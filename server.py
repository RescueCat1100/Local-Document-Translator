"""Local-only web server. Run one Uvicorn worker; do not expose publicly."""
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.request import urlopen
from zipfile import ZipFile, BadZipFile
from datetime import datetime, timezone
import json
import logging
import re
import shutil

from fastapi import FastAPI, File, Form, UploadFile, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from config import (BASE_DIR, JOBS_ROOT, CACHE_PATH, OLLAMA_URL, LANGUAGES,
                    MODELS, DEFAULT_MODEL, MAX_UPLOAD_BYTES, MAX_EXPANDED_BYTES, MAX_PENDING)
from main import run_job
from models.hunyuan import HunyuanTranslator
from utils.job_output import JobOutput, atomic_json, sha256_file, get_download_path, READY
from utils.job_queue import JobQueue, QueueFull

LOG = logging.getLogger(__name__)
WEB = BASE_DIR / "web"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
TERMINAL = READY | {"failed", "cancelled"}


def check_docx(path):
    try:
        with ZipFile(path) as z:
            infos = z.infolist()
            names = {i.filename for i in infos}
            if len(infos) > 10000 or sum(i.file_size for i in infos) > MAX_EXPANDED_BYTES:
                raise ValueError("Expanded document exceeds safe size limit")
            if len(names) != len(infos) or any(i.flag_bits & 1 for i in infos):
                raise ValueError("Duplicate or encrypted ZIP entries are not supported")
            if not {"[Content_Types].xml", "_rels/.rels", "word/document.xml"} <= names:
                raise ValueError("Not a supported Word DOCX package")
            if "word/vbaProject.bin" in names:
                raise ValueError("Macro-enabled documents are not supported")
            if z.testzip() is not None:
                raise ValueError("Damaged DOCX archive")
    except (BadZipFile, OSError, RuntimeError, NotImplementedError) as error:
        raise ValueError("Invalid or unsupported DOCX archive") from error


def recover_interrupted(jobs_root):
    # Prior web jobs are not silently resumed after a restart.
    for path in jobs_root.glob("*/manifest.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("submitted_via") != "web" or data.get("status") not in {"pending", "processing"}:
                continue
            for name in (".translated.tmp.docx", "translated.docx", ".translated.tmp.pdf", "translated.pdf"):
                (path.parent / "result" / name).unlink(missing_ok=True)
            now = datetime.now(timezone.utc).isoformat()
            data.update(status="failed", stage="finished", result=None, updated_at=now,
                        finished_at=now, error="Server restarted before the job finished. Resubmit the document.")
            atomic_json(path, data)
        except (ValueError, OSError):
            LOG.exception("Could not recover %s", path)


def create_app(*, jobs_root=JOBS_ROOT, cache_path=CACHE_PATH,
               translator_factory=HunyuanTranslator, max_pending=MAX_PENDING,
               allowed_hosts=("localhost", "127.0.0.1", "[::1]")):
    jobs_root, cache_path = Path(jobs_root), Path(cache_path)

    @asynccontextmanager
    async def lifespan(app):
        jobs_root.mkdir(parents=True, exist_ok=True)
        recover_interrupted(jobs_root)
        def runner(job, **kwargs):
            return run_job(job, cache_path=cache_path, translator_factory=translator_factory, **kwargs)
        app.state.queue = JobQueue(runner, max_pending=max_pending)
        yield
        app.state.queue.close()

    app = FastAPI(title="Local Document Translator", lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(allowed_hosts))
    app.mount("/static", StaticFiles(directory=WEB), name="static")

    @app.middleware("http")
    async def local_request_rules(request: Request, call_next):
        # Defense in depth for the loopback-only app: reject cross-origin mutations.
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            origin = request.headers.get("origin")
            expected = f"{request.url.scheme}://{request.headers.get('host', '')}"
            if origin and origin != expected:
                return JSONResponse({"detail": "Cross-origin requests are not allowed"}, status_code=403)
            if request.headers.get("sec-fetch-site") == "cross-site":
                return JSONResponse({"detail": "Cross-origin requests are not allowed"}, status_code=403)
            if request.url.path == "/api/jobs":
                length = request.headers.get("content-length")
                if length is not None:
                    try:
                        if int(length) > MAX_UPLOAD_BYTES + 1024 * 1024:
                            return JSONResponse({"detail": "Upload too large"}, status_code=413)
                    except ValueError:
                        return JSONResponse({"detail": "Invalid Content-Length"}, status_code=400)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'"
        return response

    def load_job(job_id):
        if not re.fullmatch(r"[0-9a-f]{32}", job_id):
            raise HTTPException(404, "Job not found")
        try:
            data = json.loads((jobs_root / job_id / "manifest.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise HTTPException(404, "Job not found")
        if data.get("job_id") != job_id:
            raise HTTPException(404, "Job not found")
        return data

    def public_job(data):
        # Deliberate allowlist: no source text, debug reports, local paths, or checksums.
        fields = ("job_id", "status", "stage", "progress", "original_name", "source_lang",
                  "target_lang", "document_type", "output_type", "model_key", "created_at", "updated_at", "finished_at",
                  "extracted_segments", "skipped_paragraphs", "cache", "terminology_summary", "warnings", "error")
        result = {key: data[key] for key in fields if key in data}
        result.update(app.state.queue.status(data["job_id"]))
        if data["status"] in READY and data.get("result"):
            result["download"] = {"url": f"/api/jobs/{data['job_id']}/download",
                                  "filename": data["result"]["download_name"],
                                  "size_bytes": data["result"]["size_bytes"]}
        return result

    @app.get("/")
    def home():
        return FileResponse(WEB / "index.html")

    @app.get("/api/models")
    def models():
        return {"models": [{"id": key, "label": model["label"],
                            "ollama_name": f"hf.co/tencent/Hy-MT3-{model['model_size']}-GGUF:{model['quantization']}"}
                           for key, model in MODELS.items()],
                "default": DEFAULT_MODEL, "languages": LANGUAGES}

    @app.get("/api/health")
    def health():
        try:
            with urlopen(f"{OLLAMA_URL}/api/tags", timeout=2) as res:
                data = json.load(res)
            names = [m.get("name", m.get("model", "")) for m in data.get("models", [])]
            return {"backend": "ok", "ollama": "online", "installed_models": names}
        except Exception:
            return {"backend": "ok", "ollama": "unreachable", "installed_models": []}

    @app.post("/api/jobs", status_code=202)
    def submit(file: UploadFile = File(...), source_lang: str = Form("en"),
               target_lang: str = Form("vi"), model_key: str = Form(DEFAULT_MODEL)):
        name = file.filename or ""
        extension = Path(name.replace("\\", "/")).suffix.lower()
        if extension not in {".docx", ".pdf"}:
            raise HTTPException(400, "Only .docx and .pdf files are supported")
        if source_lang not in LANGUAGES or target_lang not in LANGUAGES or source_lang == target_lang:
            raise HTTPException(400, "Choose two different supported languages")
        if model_key not in MODELS:
            raise HTTPException(400, "Unsupported model")
        job = JobOutput(jobs_root, name, source_lang, target_lang)
        accepted = False
        try:
            size = 0
            with job.source_path.open("wb") as target:
                while block := file.file.read(1024 * 1024):
                    size += len(block)
                    if size > MAX_UPLOAD_BYTES:
                        raise HTTPException(413, "Document exceeds 25 MiB")
                    target.write(block)
            if extension == ".docx":
                check_docx(job.source_path)
            else:
                # Full parsing happens in the single document worker; do not
                # run PyMuPDF concurrently in upload threads.
                with job.source_path.open("rb") as stream:
                    if not stream.read(5) == b"%PDF-":
                        raise ValueError("Invalid PDF header")
            job.update(submitted_via="web", model_key=model_key,
                       input_size_bytes=size, input_sha256=sha256_file(job.source_path))
            app.state.queue.submit(job, model_key)
            accepted = True
            return public_job(load_job(job.job_id))
        except QueueFull:
            raise HTTPException(503, "Translation queue is full. Try again later.")
        except ValueError as error:
            raise HTTPException(400, str(error))
        finally:
            file.file.close()
            if not accepted:
                shutil.rmtree(job.root, ignore_errors=True)

    @app.get("/api/jobs/{job_id}")
    def status(job_id: str):
        return public_job(load_job(job_id))

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel(job_id: str):
        data = load_job(job_id)
        if data["status"] == "cancelled":
            return public_job(data)
        if data["status"] in TERMINAL or not app.state.queue.cancel(job_id):
            raise HTTPException(409, "Job is finished or in final verification")
        return public_job(load_job(job_id))

    @app.get("/api/jobs/{job_id}/download")
    def download(job_id: str):
        load_job(job_id)
        try:
            path, filename = get_download_path(jobs_root, job_id)
        except (ValueError, OSError):
            raise HTTPException(409, "Verified output is not available")
        return FileResponse(path, filename=filename, media_type="application/pdf" if path.suffix == ".pdf" else DOCX_MIME)

    return app

app = create_app()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8000)
