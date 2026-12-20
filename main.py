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
from utils.translation_cache import SQLiteTranslationCache
from utils.translation_validator import validate_translations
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
    if input_path.suffix.lower() != ".docx" or not input_path.is_file():
        raise ValueError("Input must be an existing DOCX file")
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
        progress.report("extraction", "extracting")
        processor = DocumentProcessor(job.source_path,
                                      ignore_font_family=False,
                                      ignore_character_spacing=True)
        texts = processor.extract()
        control.check()
        job.update(extracted_segments=len(texts),
                   total_paragraphs=processor.total_paragraphs,
                   skipped_paragraphs=processor.skipped_paragraphs)
        if not texts:
            raise ValueError("No supported translatable content found")

        translator = translator_factory(
            source_lang=source_lang, target_lang=target_lang,
            model_size=model["model_size"], quantization=model["quantization"], max_input_tokens=2048,
            num_ctx=8192, num_predict=4096, base_url=OLLAMA_URL,
        )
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
                        results.append(translator.translate(text))
                        control.check()
                        progress.report(stage, phase, completed, total, unit, cache=cache)
                    return results

                t = perf_counter()
                translations = translate_with_progress(texts, "translation", "paragraphs", "segment")
                inference_time = perf_counter() - t
                primary_failures = dict(translator.failed_translations)
                job.write_report("failed_translations", {"primary": primary_failures,
                                                        "formatting": {}})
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
            "skipped_paragraphs": processor.skipped_paragraphs,
            "unresolved_formatting_anchors": processor.formatting_stats["unresolved_anchors"],
            "notation_warnings": len(processor.notation_report),
            "formatting_inference_failures": len(formatting_failures),
        }.items() if count}
        progress.report("verification", "verifying")
        job.update(formatting_statistics=dict(processor.formatting_stats),
                   cache={"hits": hits, "misses": misses},
                   timings={"inference_seconds": round(inference_time, 3),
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
        job.fail(error)
        print(f"Failed job: {job.job_id}")
        raise


if __name__ == "__main__":
    print("Available languages: en, zh, ru, vi")
    source = input("Source language [en]: ").strip() or "en"
    target = input("Target language [vi]: ").strip() or "vi"
    path = input("Input DOCX [input.docx]: ").strip() or "input.docx"
    translate_document(path, source, target)
