"""CLI / future web backend: one private output directory per translation job."""
from pathlib import Path
from time import perf_counter
try:
    from tqdm import tqdm
except ImportError:
    def tqdm(items, **kwargs):
        return items

from models.hunyuan import HunyuanTranslator
from config import BASE_DIR, JOBS_ROOT, CACHE_PATH, LANGUAGES, MODELS, DEFAULT_MODEL, OLLAMA_URL
from utils.job_queue import JobCancelled, JobControl
from document.processor import DocumentProcessor
from document.pdf_converter import PDFInputError, convert_pdf, prepare_for_translation
from utils.translation_cache import SQLiteTranslationCache
from utils.translation_validator import validate_translations
from utils.terminology import Terminology, TerminologyError
from utils.job_output import JobOutput, JobProgress, expected_body_texts

def translate_document(input_path, source_lang="en", target_lang="vi", *,
                       jobs_root=JOBS_ROOT, cache_path=CACHE_PATH, show_progress=True,
                       model_key=DEFAULT_MODEL):
    input_path = Path(input_path)
    source_lang = source_lang.strip().lower()
    target_lang = target_lang.strip().lower()
    if source_lang not in LANGUAGES or target_lang not in LANGUAGES:
        raise ValueError("Unsupported language code")
    if model_key not in MODELS:
        raise ValueError("Unsupported model")
    if input_path.suffix.lower() not in {".docx", ".pdf"} or not input_path.is_file():
        raise ValueError("Input must be an existing DOCX or PDF file")
    job = JobOutput(jobs_root, input_path.name, source_lang, target_lang)
    try:
        job.snapshot_input(input_path)
    except Exception as error:
        job.fail(error)
        raise
    return run_job(job, cache_path=cache_path, show_progress=show_progress, model_key=model_key)


def run_job(job, *, cache_path=CACHE_PATH, show_progress=False,
            model_key=DEFAULT_MODEL, control=None, translator_factory=HunyuanTranslator):
    """Process a previously created job. All SQLite access stays in this worker."""
    start = perf_counter()
    control = control or JobControl()
    source_lang, target_lang = job.manifest["source_lang"], job.manifest["target_lang"]
    model = MODELS[model_key]
    progress = JobProgress(job)
    print(f"Job ID: {job.job_id}")
    try:
        control.check()
        job.update(status="processing", model_key=model_key)
        is_pdf_input = job.source_path.suffix == ".pdf"
        conversion_report = None
        conversion_time = 0.0
        document_path = job.source_path
        if is_pdf_input:
            progress.report("extraction", "converting")
            t_conversion = perf_counter()
            raw_path = job.root / "input" / "converted.docx"
            document_path = job.root / "input" / "prepared.docx"
            conversion_report = convert_pdf(job.source_path, raw_path)
            job.write_report("conversion_report", conversion_report)
            job.update(conversion_summary=conversion_report)
            control.check()
            if conversion_report["coverage_below_minimum"]:
                raise PDFInputError("PDF conversion lost substantial text. Inspect the converted Word document or use a different converter.")
            conversion_report["reflow_adjustments"] = prepare_for_translation(raw_path, document_path)
            job.write_report("conversion_report", conversion_report)
            job.update(conversion_summary=conversion_report)
            conversion_time = perf_counter() - t_conversion
            progress.report("extraction", "converting", 1, 1, "document")
            control.check()
        progress.report("extraction", "extracting")
        processor = DocumentProcessor(document_path,
                                      ignore_font_family=False,
                                      ignore_character_spacing=True)
        texts = processor.extract()
        control.check()
        job.update(extracted_segments=len(texts),
                   total_paragraphs=processor.total_paragraphs,
                   skipped_paragraphs=processor.skipped_paragraphs)
        if not texts:
            if is_pdf_input:
                raise PDFInputError("No translatable Word text found after PDF conversion.")
            raise ValueError("No supported translatable content found")

        terminology = Terminology.load(source_lang, target_lang)
        translator = translator_factory(
            source_lang=source_lang, target_lang=target_lang,
            model_size=model["model_size"], quantization=model["quantization"], max_input_tokens=2048,
            num_ctx=8192, num_predict=4096, base_url=OLLAMA_URL,
        )
        # Bundled Hy-MT3 supports the native terminology prompt. Custom older
        # model adapters still receive source-conditioned post-processing.
        supports_prompt = callable(getattr(translator, "set_terminology", None))
        if supports_prompt:
            translator.set_terminology(terminology)
        translate_raw = getattr(translator, "translate_unchecked", translator.translate)
        terminology_records = []
        terminology_summary = {"entries":len(terminology.entries), "matched_segments":0,
                               "matched_occurrences":0, "corrections":0, "missing_terms":0,
                               "prompt_enabled":supports_prompt}
        job.update(terminology_summary=terminology_summary.copy(),
                   terminology_fingerprint=terminology.fingerprint)
        cache_settings = {
            "model": translator.model_name, "source_lang": source_lang,
            "target_lang": target_lang, "num_ctx": translator.num_ctx,
            "num_predict": translator.num_predict, "temperature": 0.7,
            "top_p": 0.6, "top_k": 20, "repeat_penalty": 1.05, "revision": 1,
        }
        job.update(model=translator.model_name)
        try:
            with SQLiteTranslationCache(cache_path, cache_settings,
                                        translator.prepare_prompt) as cache:
                translator.cache = cache
                def translate_with_progress(items, stage, phase, unit):
                    control.check()
                    total = len(items)
                    progress.report(stage, phase, 0, total, unit, cache=cache)
                    results = []
                    for completed, text in enumerate(tqdm(
                        items, desc=phase, unit=unit, disable=not show_progress
                    ), start=1):
                        control.check()
                        translated = translate_raw(text)
                        if text not in translator.failed_translations and source_lang != target_lang:
                            translated, term_report = terminology.apply(text, translated)
                            if term_report["matched"]:
                                terminology_summary["matched_segments"] += 1
                                terminology_summary["matched_occurrences"] += term_report["matched"]
                                terminology_summary["corrections"] += len(term_report["corrections"])
                                terminology_summary["missing_terms"] += len(term_report["missing"])
                                if term_report["corrections"] or term_report["missing"]:
                                    terminology_records.append({"stage":phase,"segment":completed,
                                                                **term_report})
                        results.append(translated)
                        control.check()
                        progress.report(stage, phase, completed, total, unit, cache=cache)
                    return results

                t = perf_counter()
                translations = translate_with_progress(texts, "translation", "paragraphs", "segment")
                inference_time = perf_counter() - t
                primary_failures = dict(translator.failed_translations)
                job.write_report("failed_translations", {"primary": primary_failures,
                                                        "formatting": {}})
                job.write_report("terminology_report", {"summary": terminology_summary,
                    "glossary_fingerprint": terminology.fingerprint, "records": terminology_records})
                progress.report("validation", "validating", cache=cache)
                t = perf_counter()
                validation = validate_translations(texts, translations,
                    source_lang=source_lang, target_lang=target_lang,
                    failed_translations=primary_failures)
                job.write_report("validation_report", validation)
                summary = validation["summary"]
                validation_time = perf_counter() - t
                job.update(validation_summary=summary,
                           primary_failed_unique_texts=len(primary_failures))
                # Primary inference failure means untranslated fallback text.
                # Never advertise that document as a successful translation.
                if primary_failures or summary["invalid_output_segments"]:
                    raise RuntimeError("Primary translation failed; retry the job")

                control.check()
                progress.report("formatting", "planning", cache=cache)
                expected = expected_body_texts(processor, translations)
                t = perf_counter()
                def formatting_progress(phase, completed, total):
                    control.check()
                    progress.report("formatting", phase, completed, total, "segment", cache=cache)

                processor.inject(
                    translations,
                    translate_batch=lambda items: translate_with_progress(
                        items, "formatting", "anchors", "anchor"),
                    progress_callback=formatting_progress,
                )
                formatting_time = perf_counter() - t
                formatting_failures = dict(translator.failed_translations)
                hits, misses = cache.hits, cache.misses
        finally:
            translator.cache = {}

        job.write_report("failed_translations", {"primary": primary_failures,
                                                 "formatting": formatting_failures})
        job.write_report("terminology_report", {"summary": terminology_summary,
            "glossary_fingerprint": terminology.fingerprint, "records": terminology_records})
        job.update(terminology_summary=terminology_summary)
        job.write_report("formatting_report", {
            "statistics": dict(processor.formatting_stats),
            "style_differences": dict(processor.style_difference_stats),
            "protected_elements": dict(processor.protected_elements),
            "skip_reasons": dict(processor.skip_reasons),
            "notation_warnings": processor.notation_report,
            "unresolved": processor.formatting_report,
        })
        warnings = {key: count for key, count in {
            "flagged_segments": summary["flagged_segments"],
            "terminology_missing": terminology_summary["missing_terms"],
            "skipped_paragraphs": processor.skipped_paragraphs,
            "unresolved_formatting_anchors": processor.formatting_stats["unresolved_anchors"],
            "notation_warnings": len(processor.notation_report),
            "formatting_inference_failures": len(formatting_failures),
            "pdf_conversion_coverage_warning": int(bool(conversion_report and conversion_report["coverage_warning"])),
            "pdf_conversion_pages_without_native_text": len(conversion_report["pages_without_native_text"]) if conversion_report else 0,
        }.items() if count}
        progress.report("verification", "verifying")
        job.update(skipped_paragraphs=processor.skipped_paragraphs,
                   formatting_statistics=dict(processor.formatting_stats),
                   cache={"hits": hits, "misses": misses},
                   timings={"conversion_seconds": round(conversion_time, 3),
                            "inference_seconds": round(inference_time, 3),
                            "validation_seconds": round(validation_time, 3),
                            "formatting_seconds": round(formatting_time, 3)})
        control.begin_commit()
        result_path = job.publish(processor, expected, warnings)
        # Record total time in console; final manifest is already published.
        print(f"Status: {job.manifest['status']}")
        print(f"Output: {result_path}")
        print(f"Cache hits: {hits}; misses: {misses}")
        print(f"Total time: {perf_counter() - start:.2f}s")
        return job.manifest
    except JobCancelled:
        job.cancel()
        return job.manifest
    except Exception as error:
        job.fail(error, public_message=str(error) if isinstance(error, (PDFInputError, TerminologyError)) else None)
        print(f"Failed job: {job.job_id}")
        raise


if __name__ == "__main__":
    print("Available languages: en, zh, ru, vi")
    source = input("Source language [en]: ").strip() or "en"
    target = input("Target language [vi]: ").strip() or "vi"
    path = input("Input DOCX/PDF [input.docx]: ").strip() or "input.docx"
    translate_document(path, source, target)
