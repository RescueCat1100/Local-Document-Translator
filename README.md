# Local Document Translator

A local FastAPI + vanilla JavaScript application for the existing Word translation pipeline. The app uses Hy-MT3 via Ollama, SQLite caching, V4 document processing, existing validation and job-based verified output.

## Start on Windows

1. Extract the ZIP into a new folder, and open PowerShell in the resulting `word_translator` directory.
2. If you already have a working `models/hunyuan.py`, copy it into the new directory over the bundled fallback. It should expose the constructor, `translate(text)`, `prepare_prompt(text)`, `model_name`, `num_ctx`, `num_predict`, `cache` and `failed_translations` from the previous project. Keeping it preserves the exact prompt/cache key.
3. Optionally copy your existing `cache/translations.db` into `word_translator/cache/translations.db`. Stop old translation processes before copying. The existing cache schema and revision are unchanged. If your original prompt or settings differ, those entries will correctly miss.
4. In your preferred Python environment (Python 3.10+):

       python -m pip install -r requirements.txt

5. Make sure Ollama is running, and check the model:

       ollama list
       ollama pull hf.co/tencent/Hy-MT3-1.8B-GGUF:Q8_0

   Only pull if the model is not already installed. Optional larger model:

       ollama pull hf.co/tencent/Hy-MT3-7B-GGUF:Q4_K_M

6. Start:

       python server.py

7. Open **http://127.0.0.1:8000**. Choose a DOCX and source/target language; submit. Watch progress, then download the document. The download is the job-specific verified file, not a shared translated.docx.

The bundled model uses the raw Ollama endpoint `http://localhost:11434/api/generate` with the known Hy-MT3 special-token prompt and a conservative byte-based split budget. It does not download Hugging Face tokenizers or require PyTorch. If your existing translator uses requests, retain its dependencies as well.

## Files

- `server.py`: FastAPI application and endpoints.
- `config.py`: model list, local Ollama URL, job paths and upload limits.
- `main.py`: CLI entry point (still works) and refactored run_job.
- `models/hunyuan.py`: self-contained fallback Hy-MT3 backend.
- `document/processor.py`: existing V4 processor.
- `utils/job_output.py`: progress, manifests, verification and publication (plus cancelled state).
- `utils/job_queue.py`: bounded FIFO, one active job, cancellation.
- `utils/translation_cache.py` and `utils/translation_validator.py`: existing code.
- `web/`: frontend.
- `tests/test_web.py`: integration test using simulated translation.

You can merge these files into your existing project instead of starting a new folder. Back up your current main.py and utils/job_output.py first. Preserve any other model modules or logging utilities you already use. Do not run the CLI simultaneously with the server if you want to guarantee a single translation job.

## API

| Method | Path | Purpose |
| --- | --- | --- |
| GET | / | Frontend |
| GET | /api/health | Backend and Ollama status |
| GET | /api/models | Configured models and languages |
| POST | /api/jobs | Multipart: file, source_lang, target_lang, model_key |
| GET | /api/jobs/{job_id} | Progress and status |
| POST | /api/jobs/{job_id}/cancel | Cancel queued job or request active-job cancellation |
| GET | /api/jobs/{job_id}/download | Check verified result and download |

API docs: http://127.0.0.1:8000/docs

Example PowerShell (use curl.exe, not the PowerShell curl alias):

    curl.exe -F "file=@input.docx" -F "source_lang=en" -F "target_lang=vi" -F "model_key=hy-1.8b-q8" http://127.0.0.1:8000/api/jobs

The server queues the job and returns HTTP 202 with its ID. The frontend polls every second and saves only job IDs to browser localStorage to recover the list on refresh. Dismissing a job from the list does not delete any stored files.

## Behaviour and limitations

- Only one active job and up to eight waiting jobs. Do not use multiple Uvicorn workers or auto-reload while processing.
- Queued cancellations are immediate. Active cancellations are cooperative, checked between segments and formatting operations; they cannot interrupt an already-running Ollama HTTP request (potentially up to its timeout). Final verification/publication is not cancellable.
- A cancelled or failed job cannot be downloaded. Successful cached translations remain reusable. A server restart marks previously unfinished web jobs as failed; resubmit to reuse the cache. It does not automatically restore the queue.
- Accepted file size is 25 MiB; ZIP expansion is bounded at 200 MiB and 10,000 members. The multipart request is parsed by the framework before the file is validated; this is not an Internet-facing DoS control.
- Translation quality remains separate from structural verification. Outputs with detected issues are available with review warnings. Source text in unsupported Word features may remain untranslated, and exact inline formatting/layout is not guaranteed.
- Input files, output files, diagnostic reports and the SQLite cache remain on disk. No automatic expiry, encryption, authentication or per-user isolation is provided. Only the translated document is exposed by the download endpoint; internal reports remain local.
- Local-only: the server binds to 127.0.0.1, restricts Host and cross-origin mutations, and uses no external frontend resources. Do not expose it via a public IP, reverse proxy or Cloudflare Tunnel yet. Public deployment needs authentication and per-job ownership, stronger upload/request limits, retention, isolation and cleanup.

## Tests

    python -m pip install -r requirements-dev.txt
    python -m unittest discover -s tests -v

The tests use a stub translator, verify the DOCX output, and cover cache reuse, queued and active cancellation, queue capacity, invalid uploads, blocked cross-origin submission, failed jobs, and tamper detection. They do not require Ollama.

Manual browser smoke test (Ollama running):
- Confirm health indicator, select a DOCX, and submit.
- Confirm job ID/progress and download appear.
- Open the downloaded Word document; confirm translation and layout.
- Resubmit the same document; check cache hits.
- Submit two new docs; cancel the waiting one and check it never exposes a download.
- Reload the browser; previously submitted jobs should still appear.

Live Ollama and visual browser execution have not been verified in the development environment.
