import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
JOBS_ROOT = BASE_DIR / "output" / "jobs"
CACHE_PATH = BASE_DIR / "cache" / "translations.db"
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434").rstrip("/")
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_EXPANDED_BYTES = 200 * 1024 * 1024
MAX_PENDING = 8
LANGUAGES = {"en": "English", "zh": "Chinese", "ru": "Russian", "vi": "Vietnamese"}
MODELS = {
    "hy-1.8b-q8": {"label": "Hy-MT3 1.8B · Q8_0", "model_size": "1.8B", "quantization": "Q8_0"},
    "hy-7b-q4": {"label": "Hy-MT3 7B · Q4_K_M", "model_size": "7B", "quantization": "Q4_K_M"},
}
DEFAULT_MODEL = "hy-1.8b-q8"
