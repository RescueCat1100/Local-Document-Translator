"""Conservative, dependency-free translation integrity checks.

Find potential problems without modifying any translation or cache entry.
A clean report is not proof of semantic or mathematical equivalence.
"""
import json
import re
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Optional


# Retain decimal/thousands separators deliberately: e.g. 1,200 and 1.200
# may mean different things. Locale changes are review items, not auto-errors.
_NUMBER = re.compile(
    r"[+\-−]?\d+(?:[.,]\d+)*(?:[eE][+\-−]?\d+)?(?:[ \u00a0\u202f]?[%‰])?"
)
_MATH = frozenset("⁰¹²³⁴⁵⁶⁷⁸⁹₀₁₂₃₄₅₆₇₈₉∑∏∫√∞≤≥≠±×÷∂∇=∝≈≡∈∉∪∩‖→↔")


def _number_counts(text: str) -> Counter:
    def normalise(token):
        # Normalise decimal digit scripts, Unicode minus and spacing before %.
        # Do not normalise comma/dot or strip mathematical signs.
        return "".join(
            str(unicodedata.decimal(c)) if c.isdecimal() else
            "-" if c == "−" else c.lower()
            for c in token if not c.isspace()
        )
    return Counter(normalise(m.group()) for m in _NUMBER.finditer(text))


def _notation_counts(text: str) -> Counter:
    return Counter(c for c in text if (
        c in _MATH
        or 0x1D400 <= ord(c) <= 0x1D7FF
        or (0x0370 <= ord(c) <= 0x03FF and c.isalpha())
        or (0x1F00 <= ord(c) <= 0x1FFF and c.isalpha())
    ))


def _differences(source: Counter, target: Counter) -> dict:
    return {"missing": dict(source - target), "added": dict(target - source)}


def validate_translations(
    texts: list[str],
    translations: list[str],
    *,
    source_lang: Optional[str] = None,
    target_lang: Optional[str] = None,
    failed_translations: Optional[dict] = None,
) -> dict:
    """Check primary segment outputs before DOCX injection (zero-based indices)."""
    if len(texts) != len(translations):
        raise ValueError("Translation count does not match source segment count")

    counts = Counter()
    flagged = []
    unchanged = 0
    changed = 0
    empty = 0
    failed_translations = failed_translations or {}
    same_language = bool(source_lang and target_lang and
                         source_lang.lower() == target_lang.lower())

    for index, (source, target) in enumerate(zip(texts, translations)):
        if not isinstance(source, str):
            raise TypeError(f"Source segment {index} must be a string")
        issues = []
        if not isinstance(target, str) or (source.strip() and not target.strip()):
            empty += 1
            issues.append({"type": "empty_or_invalid_output", "priority": "error"})
        else:
            original = unicodedata.normalize("NFC", source.strip())
            translated = unicodedata.normalize("NFC", target.strip())
            if original == translated:
                unchanged += 1
                if not same_language and any(c.isalpha() for c in original):
                    issues.append({"type": "unchanged_text", "priority": "review"})
            else:
                changed += 1
            for kind, counter in (("number_mismatch", _number_counts),
                                  ("notation_mismatch", _notation_counts)):
                diff = _differences(counter(original), counter(translated))
                if diff["missing"] or diff["added"]:
                    issues.append({"type": kind, "priority": "high_review", **diff})

        # Hunyuan records full source text on failure and returns the original.
        if source in failed_translations:
            issues.append({"type": "reported_inference_failure", "priority": "error",
                           "detail": str(failed_translations[source])})

        if issues:
            counts.update(item["type"] for item in issues)
            flagged.append({"segment_index": index, "source": source,
                            "translation": target if isinstance(target, str) else None,
                            "issues": issues})

    return {
        "summary": {
            "total_segments": len(texts),
            "changed_segments": changed,
            "unchanged_segments": unchanged,
            "invalid_output_segments": empty,
            "flagged_segments": len(flagged),
            "issue_counts": dict(counts),
        },
        "flagged": flagged,
    }


def save_validation_report(report: dict, output_path) -> None:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as file:
        json.dump(report, file, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    source = ["Growth was 5.2% in 2025.", "Let 𝑀 = 3.", "SVM", "Hello"]
    target = ["Tăng trưởng đạt 5,2% năm 2025.", "Cho М = 4.", "SVM", "Xin chào"]
    result = validate_translations(source, target, source_lang="en", target_lang="vi")
    print(json.dumps(result, ensure_ascii=False, indent=2))
