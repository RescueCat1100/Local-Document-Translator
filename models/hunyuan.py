"""Standalone Ollama raw API backend, using the validated Hy-MT3 prompt format.

You can retain your existing models/hunyuan.py instead if it exposes the same
constructor and translate(), prepare_prompt(), cache, failed_translations.
"""
import logging
import re
import unicodedata
import json
from urllib.request import Request, urlopen
from utils.terminology import Terminology

LOGGER = logging.getLogger(__name__)

class HunyuanTranslator:
    LANGUAGES = {"en": "English", "zh": "Chinese", "ru": "Russian", "vi": "Vietnamese"}
    CHINESE_LANGUAGES = {"en": "英语", "zh": "中文", "ru": "俄语", "vi": "越南语"}

    def __init__(self, source_lang="en", target_lang="vi", model_size="1.8B",
                 quantization="Q8_0", max_input_tokens=2048, num_ctx=8192,
                 num_predict=4096, base_url="http://localhost:11434"):
        self.source_lang = source_lang
        self.target_lang = target_lang
        self.model_name = f"hf.co/tencent/Hy-MT3-{model_size}-GGUF:{quantization}"
        self.max_input_tokens = max_input_tokens  # conservative UTF-8 byte budget
        self.num_ctx, self.num_predict = num_ctx, num_predict
        self.base_url = base_url.rstrip("/")
        self.cache = {}
        self.failed_translations = {}
        self.terminology = Terminology.load(source_lang, target_lang)

    def set_terminology(self, terminology):
        if (terminology.source_lang, terminology.target_lang) != (self.source_lang, self.target_lang):
            raise ValueError("Glossary language pair does not match the translator")
        self.terminology = terminology

    def prepare_prompt(self, text):
        if "zh" in (self.source_lang, self.target_lang):
            target = self.CHINESE_LANGUAGES[self.target_lang]
            prompt = (f"将以下文本翻译为{target}，"
                      "注意只需要输出翻译后的结果，不要额外解释：\n\n"
                      f"{text}")
        else:
            target = self.LANGUAGES[self.target_lang]
            prompt = (f"Translate the following text into {target}. "
                      "Note that you should only output the translated "
                      "result without any additional explanation:\n\n"
                      f"{text}")
        prefix = self.terminology.prompt_prefix(text, chinese="zh" in (self.source_lang,self.target_lang))
        return "<｜hy_begin▁of▁sentence｜><｜hy_User｜>" + prefix + prompt + "<｜hy_Assistant｜>"

    def count_tokens(self, text):
        return len(self.prepare_prompt(text).encode("utf-8"))

    def split_text(self, text):
        remaining = unicodedata.normalize("NFC", text.strip())
        chunks = []
        while remaining:
            if self.count_tokens(remaining) <= self.max_input_tokens:
                chunks.append(remaining)
                break
            low, high, best = 1, len(remaining), 0
            while low <= high:
                mid = (low+high)//2
                if self.count_tokens(remaining[:mid]) <= self.max_input_tokens:
                    best, low = mid, mid + 1
                else:
                    high = mid - 1
            if not best:
                raise ValueError("Input budget too small")
            candidate = remaining[:best]
            boundaries = list(re.finditer(r"[。！？；]|[.!?;](?=\s)|\n", candidate))
            spaces = list(re.finditer(r"\s+", candidate))
            if boundaries:
                cut = boundaries[-1].end()
            elif spaces and spaces[-1].start() > best//2:
                cut = spaces[-1].start()
            else:
                cut = best
            # Do not split a matched multi-word term across requests.
            for match in self.terminology.matches(remaining):
                if match.start < cut < match.end:
                    if match.start > 0:
                        cut = match.start
                    elif self.count_tokens(remaining[:match.end]) <= self.max_input_tokens:
                        cut = match.end
                    else:
                        raise ValueError("Glossary term exceeds input budget")
                    break
            if not cut or self.count_tokens(remaining[:cut]) > self.max_input_tokens:
                raise ValueError("Unable to fit text and terminology in input budget")
            chunks.append(remaining[:cut].strip())
            remaining = remaining[cut:].strip()
        return chunks

    def _translate_raw(self, text):
        payload = {"model": self.model_name, "prompt": self.prepare_prompt(text),
                   "raw": True, "stream": False, "keep_alive": "30m",
                   "options": {"temperature": 0.7, "top_p": 0.6, "top_k": 20,
                               "repeat_penalty": 1.05, "num_predict": self.num_predict,
                               "num_ctx": self.num_ctx}}
        req = Request(f"{self.base_url}/api/generate", json.dumps(payload).encode("utf-8"),
                      headers={"Content-Type": "application/json"})
        with urlopen(req, timeout=300) as response:
            data = json.load(response)
        if not data.get("done") or data.get("done_reason") == "length":
            raise ValueError("Incomplete or truncated translation")
        result = (data.get("response") or "").strip()
        if not result:
            raise ValueError("Empty translation")
        return result

    def translate_unchecked(self, text):
        """Return model output; cache raw chunks, not post-processed text."""
        if not text.strip() or self.source_lang == self.target_lang:
            return text
        try:
            results = []
            for chunk in self.split_text(text):
                translated = self.cache.get(chunk)
                if translated is None:
                    translated = self._translate_raw(chunk)
                    self.cache[chunk] = translated
                results.append(translated)
            self.failed_translations.pop(text, None)
            return " ".join(results)
        except Exception as error:
            LOGGER.warning("Translation request failed: %s", error)
            self.failed_translations[text] = str(error)
            return text

    def translate(self, text):
        result = self.translate_unchecked(text)
        if text in self.failed_translations or self.source_lang == self.target_lang:
            return result
        return self.terminology.apply(text, result)[0]

    def translate_batch(self, texts):
        return [self.translate(text) for text in texts]
