import torch
from transformers import MarianMTModel, MarianTokenizer
import re 
import logging

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

class OpusTranslator:

    LANGUAGES = {
        "english": "en",
        "vietnamese": "vi",
        "chinese": "zh",
        "russian": "ru"
    }

    SUPPORTED_PAIRS = {
        ("en", "vi"),
        ("zh", "vi"),
        ("ru", "vi"),
        ("vi", "en"),
        ("vi", "ru"),
    }

    def __init__(
        self,
        source_lang="en",
        target_lang="vi",
        batch_size=32,
        num_beams=4,
        max_input_tokens=256
    ):
        self.source_lang = self.normalize_language(source_lang)
        self.target_lang = self.normalize_language(target_lang)
        self.cache = {}
        self.batch_size = batch_size
        self.num_beams = num_beams

        self.device = (
            "cuda" if torch.cuda.is_available() else "cpu"
        )

        pair = (self.source_lang, self.target_lang)

        if pair not in self.SUPPORTED_PAIRS:
            raise ValueError(f"Unsupported language pair: {pair}")

        self.model_name = (
            f"Helsinki-NLP/opus-mt-"
            f"{self.source_lang}-{self.target_lang}"
        )

        print(f"Loading model: {self.model_name}")
        print(f"Using device: {self.device}")

        self.tokenizer = MarianTokenizer.from_pretrained(
            self.model_name
        )

        self.model = MarianMTModel.from_pretrained(
            self.model_name
        )

        self.model = self.model.to(self.device)
        self.max_input_tokens = min(
            max_input_tokens,
            self.model.config.max_position_embeddings
        )
        if self.device == "cuda":
            self.model = self.model.half()

        self.model.eval()

        print("Model loaded successfully.")


        self.failed_translations = {}
        self.logger = logging.getLogger(self.__class__.__name__)
    def prepare_text(self, text: str) -> str:

        if (self.source_lang, self.target_lang) == ("en", "vi"):
            return f">>vie<< {text}"

        return text


    def count_tokens(self, text: str) -> int:

        return len(
            self.tokenizer.encode(
                self.prepare_text(text),
                add_special_tokens=True,
                truncation=False
            )
        )
    def split_text(self, text: str) -> list[str]:

        remaining = text.strip()
        chunks = []

        while remaining:

            # No splitting required
            if self.count_tokens(remaining) <= self.max_input_tokens:
                chunks.append(remaining)
                break

            # Find a prefix that fits the token limit
            low = 1
            high = len(remaining)
            best = 0

            while low <= high:

                mid = (low + high) // 2

                if self.count_tokens(
                    remaining[:mid]
                ) <= self.max_input_tokens:

                    best = mid
                    low = mid + 1

                else:
                    high = mid - 1

            if best == 0:
                raise ValueError("Unable to split input")

            candidate = remaining[:best]

            # Prefer sentence boundaries
            boundaries = list(re.finditer(
                r"[。！？；]|[.!?;](?=\s)|\n",
                candidate
            ))

            if boundaries:

                split_at = boundaries[-1].end()

            else:

                # Otherwise prefer word boundaries
                spaces = list(re.finditer(r"\s+", candidate))

                if spaces and spaces[-1].start() > best // 2:
                    split_at = spaces[-1].start()
                else:
                    split_at = best

            chunk = remaining[:split_at].strip()

            if chunk:
                chunks.append(chunk)

            remaining = remaining[split_at:].strip()

        return chunks
    @classmethod
    def normalize_language(cls, language):
        language = language.lower().strip()
        return cls.LANGUAGES.get(language, language)

    @torch.inference_mode()
    def _translate_batch_raw(
        self,
        texts: list[str],
        num_beams=None
    ) -> list[str]:

        results = []

        beams = (
            self.num_beams
            if num_beams is None
            else num_beams
        )

        for start in range(0, len(texts), self.batch_size):

            batch = texts[start:start + self.batch_size]

            prepared = [
                self.prepare_text(text)
                for text in batch
            ]

            inputs = self.tokenizer(
                prepared,
                return_tensors="pt",
                padding=True,
                truncation=False
            )

            max_length = self.model.config.max_position_embeddings

            if inputs["input_ids"].shape[1] > max_length:
                raise ValueError(
                    f"Input exceeds {max_length} tokens"
                )

            inputs = inputs.to(self.device)

            outputs = self.model.generate(
                **inputs,
                max_length=min(512, max_length),
                num_beams=beams,
                do_sample=False
            )

            translations = self.tokenizer.batch_decode(
                outputs,
                skip_special_tokens=True
            )

            results.extend(translations)

        return results

    def _translate_cached(
        self,
        texts: list[str]
    ) -> list[str]:

        missing = list(dict.fromkeys(
            text for text in texts
            if not self.cache.get(text, "").strip()
        ))

        fallback = {}

        if missing:

            translations = self._translate_batch_raw(missing)

            if len(translations) != len(missing):
                raise RuntimeError("Translation count mismatch")

            for original, translated in zip(
                missing, translations
            ):

                if not translated.strip():

                    self.logger.warning(
                        f"Empty translation: {original!r}"
                    )

                    # Retry using a different beam size
                    retry_beams = (
                        1 if self.num_beams > 1 else 4
                    )

                    translated = self._translate_batch_raw(
                        [original],
                        num_beams=retry_beams
                    )[0]

                if not translated.strip():

                    self.logger.error(
                        f"Translation failed: {original!r}"
                    )

                    self.failed_translations[original] = (
                        "Empty model output"
                    )

                    # Retain original text temporarily.
                    fallback[original] = original

                else:

                    self.cache[original] = translated

                    self.failed_translations.pop(
                        original, None
                    )

        return [
            fallback[text]
            if text in fallback
            else self.cache[text]
            for text in texts
        ]
    
    def translate_batch(self, texts: list[str]) -> list[str]:
        all_chunks = []
        mapping = []

        # Extract and split all input texts
        for text in texts:

            start = len(all_chunks)

            chunks = self.split_text(text)

            all_chunks.extend(chunks)

            end = len(all_chunks)

            mapping.append((start, end))

        # Translate all chunks
        translations = (
            self._translate_cached(all_chunks)
            if all_chunks else []
        )

        if len(translations) != len(all_chunks):
            raise RuntimeError("Translation count mismatch")

        # Reconstruct original inputs
        results = []

        for original, (start, end) in zip(texts, mapping):

            if start == end:
                results.append(original)
                continue

            result = " ".join(translations[start:end])

            results.append(result)

        return results
    def translate(self, text: str) -> str:

        if not text.strip():
            return text

        return self.translate_batch([text])[0]
    
if __name__ == "__main__":

    print("Available languages: en, zh, ru, vi")

    source = input("Source language: ").strip()
    target = input("Target language: ").strip()

    translator = OpusTranslator(
        source_lang=source,
        target_lang=target
    )

    while True:

        text = input("\nEnter text: ")

        if text.lower() == "exit":
            break

        result = translator.translate(text)

        print("\nTranslation:")
        print(result)