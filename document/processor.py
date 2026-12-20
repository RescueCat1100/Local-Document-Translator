import re
import unicodedata
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path
from typing import Callable, Optional

from docx import Document
from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph
from docx.text.run import Run


@dataclass
class StyleGroup:
    text: str
    style: tuple
    template: Run


@dataclass
class TextSegment:
    text: str
    runs: list[Run]
    paragraph: Paragraph
    groups: list[StyleGroup]
    base: StyleGroup


class DocumentProcessor:
    def __init__(self, input_path: str, *, ignore_font_family: bool = False,
                 ignore_character_spacing: bool = False):
        self.input_path = Path(input_path)
        self.doc = Document(input_path)
        self.segments: list[TextSegment] = []
        self.skipped_paragraphs = 0
        self.total_paragraphs = 0
        self.skip_reasons = Counter()
        self.formatting_report = []
        self.formatting_stats = Counter()
        self.ignore_font_family = ignore_font_family
        self.ignore_character_spacing = ignore_character_spacing
        self.partially_supported_paragraphs = 0
        self.protected_elements = Counter()
        self.style_difference_stats = Counter()
        self.notation_report = []

    def _walk_paragraphs(self, container):
        for element in container:
            if element.tag == qn("w:p"):
                yield Paragraph(element, self.doc)
            elif element.tag == qn("w:tbl"):
                for cell in element.xpath("./w:tr/w:tc"):
                    yield from self._walk_paragraphs(cell)

    def _get_run_style(self, run: Run) -> tuple:
        props = run._r.rPr
        if props is None:
            return ()

        # Ignore proofing and language metadata, not visual styling.
        ignored = {qn("w:lang"), qn("w:noProof")}
        if self.ignore_character_spacing:
            ignored.add(qn("w:spacing"))
        if self.ignore_font_family:
            ignored.add(qn("w:rFonts"))

        def signature(element):
            return (
                element.tag,
                tuple(sorted(element.attrib.items())),
                element.text or "",
                tuple(signature(child) for child in element),
            )

        return tuple(sorted(
            (signature(child) for child in props if child.tag not in ignored),
            key=repr,
        ))

    # These elements are opaque barriers, not text to send to the model.
    # Other elements (fields, revisions, hyperlinks, etc.) still cause a skip.
    _RUN_BARRIERS = {qn("w:drawing"), qn("w:pict"), qn("w:tab"),
                     qn("w:br"), qn("w:cr"), "{http://schemas.openxmlformats.org/markup-compatibility/2006}AlternateContent"}
    _PARAGRAPH_BARRIERS = {"{http://schemas.openxmlformats.org/markup-compatibility/2006}AlternateContent"}

    def _is_safe_paragraph(self, paragraph: Paragraph) -> bool:
        paragraph_tags = {qn("w:pPr"), qn("w:r")} | self._PARAGRAPH_BARRIERS
        run_tags = {qn("w:rPr"), qn("w:t")} | self._RUN_BARRIERS
        reasons = {child.tag.split("}")[-1] for child in paragraph._p
                   if child.tag not in paragraph_tags}
        reasons.update(child.tag.split("}")[-1] for run in paragraph.runs
                       for child in run._r if child.tag not in run_tags)
        if reasons:
            self.skip_reasons.update(reasons)
        return not reasons

    def _split_barrier_runs(self, paragraph):
        # Split a mixed run into text-only runs and opaque barrier runs.
        # Copy the original run attributes and rPr; move original child nodes
        # rather than copying drawings/relationship IDs. Do not split pure runs.
        for run in list(paragraph.runs):
            element = run._r
            contents = [c for c in element if c.tag != qn("w:rPr")]
            if not any(c.tag in self._RUN_BARRIERS for c in contents):
                continue
            self.protected_elements.update(c.tag.split("}")[-1] for c in contents
                                           if c.tag in self._RUN_BARRIERS)
            if not any(c.tag == qn("w:t") for c in contents):
                continue
            chunks = []
            for child in contents:
                if (child.tag == qn("w:t") and chunks
                        and chunks[-1][0].tag == qn("w:t")):
                    chunks[-1].append(child)
                else:
                    chunks.append([child])
            for chunk in chunks:
                new = deepcopy(element)
                for child in list(new):
                    if child.tag != qn("w:rPr"):
                        new.remove(child)
                for child in chunk:
                    new.append(child)
                element.addprevious(new)
            paragraph._p.remove(element)

    def _text_islands(self, paragraph):
        # A text island is a contiguous set of text-only runs. Never move
        # translated text across a tab, break, drawing or AlternateContent.
        self._split_barrier_runs(paragraph)
        island = []
        for child in paragraph._p:
            if child.tag == qn("w:pPr"):
                continue
            if (child.tag == qn("w:r") and all(
                    c.tag in {qn("w:rPr"), qn("w:t")} for c in child)):
                island.append(Run(child, paragraph))
            else:
                if island:
                    yield island
                    island = []
                if child.tag in self._PARAGRAPH_BARRIERS:
                    self.protected_elements[child.tag.split("}")[-1]] += 1
        if island:
            yield island

    def _get_style_groups(self, runs: list[Run]) -> list[StyleGroup]:
        groups = []
        for style, items in groupby(runs, key=self._get_run_style):
            members = list(items)
            text = "".join(run.text for run in members)
            if text.strip():
                # Pick a representative original style by text coverage, so
                # ignored spacing/font variations do not arbitrarily win.
                weights = Counter()
                representatives = {}
                for run in members:
                    if not run.text.strip():
                        continue
                    props = run._r.rPr
                    key = str(props.xml) if props is not None else ""
                    weights[key] += len(run.text.strip())
                    representatives.setdefault(key, run)
                template = representatives[weights.most_common(1)[0][0]]
                groups.append(StyleGroup(text, style, template))
        return groups

    @staticmethod
    def _dominant_style(groups: list[StyleGroup]) -> StyleGroup:
        weights = Counter()
        for group in groups:
            weights[group.style] += len(group.text.strip())
        # Ties use the first style encountered in the paragraph.
        style = weights.most_common(1)[0][0]
        return next(group for group in groups if group.style == style)

    def extract(self) -> list[str]:
        self.segments.clear()
        self.skipped_paragraphs = 0
        self.total_paragraphs = 0
        self.skip_reasons.clear()

        self.partially_supported_paragraphs = 0
        self.protected_elements.clear()
        for paragraph in self._walk_paragraphs(self.doc.element.body):
            self.total_paragraphs += 1
            if not self._is_safe_paragraph(paragraph):
                self.skipped_paragraphs += 1
                continue
            protected = any(c.tag in self._PARAGRAPH_BARRIERS for c in paragraph._p) or any(
                c.tag in self._RUN_BARRIERS for run in paragraph.runs for c in run._r)
            found_text = False
            for runs in self._text_islands(paragraph):
                text = "".join(run.text for run in runs)
                if not any(char.isalpha() for char in text):
                    continue
                groups = self._get_style_groups(runs)
                self.segments.append(TextSegment(
                    text=text, runs=runs, paragraph=paragraph,
                    groups=groups, base=self._dominant_style(groups),
                ))
                found_text = True
            if protected and found_text:
                self.partially_supported_paragraphs += 1

        return [segment.text.strip() for segment in self.segments]

    @staticmethod
    def _find_phrase(text: str, phrase: str):
        # Case-insensitive matching, flexible whitespace, whole-word edges.
        phrase = phrase.strip()
        if not phrase:
            return []
        pattern = r"\s+".join(re.escape(part) for part in phrase.split())
        if re.match(r"\w", phrase[0]):
            pattern = r"(?<!\w)" + pattern
        if re.match(r"\w", phrase[-1]):
            pattern += r"(?!\w)"
        return [m.span() for m in re.finditer(pattern, text, re.IGNORECASE)]

    @staticmethod
    def _notation_chars(text: str):
        # Mathematical alphanumeric symbols, Greek letters, superscript/
        # subscript digits and a few common mathematical operators. This is
        # a diagnostic, not a mathematical-equivalence checker.
        return Counter(c for c in text if (
            0x1D400 <= ord(c) <= 0x1D7FF
            or 0x0370 <= ord(c) <= 0x03FF and c.isalpha()
            or c in "⁰¹²³⁴⁵⁶⁷⁸⁹₀₁₂₃₄₅₆₇₈₉∑∏∫√∞≤≥≠±×÷∂∇"
        ))

    @classmethod
    def _is_literal_anchor(cls, phrase: str) -> bool:
        # Do not ask an MT model to translate mathematical notation,
        # standalone punctuation, numbers, or acronym-only strings.
        return (
            bool(cls._notation_chars(phrase))
            or not any(c.isalpha() for c in phrase)
            or bool(re.fullmatch(r"\(?[A-Z][A-Z0-9-]{1,}\)?[.,;:]?", phrase))
        )

    @staticmethod
    def _style_diff(base, group):
        def by_tag(style):
            result = {}
            for prop in style:
                result.setdefault(prop[0], []).append(prop)
            return result
        first, second = by_tag(base.style), by_tag(group.style)
        return sorted(tag.split("}")[-1] for tag in first.keys() | second.keys()
                      if first.get(tag) != second.get(tag))

    @staticmethod
    def _normalise_with_offsets(value):
        # NFC + casefold, while retaining positions in the original target.
        # Do not use NFKC: that would conflate mathematical symbols with letters.
        pieces, offsets = [], []
        start = 0
        while start < len(value):
            end = start + 1
            while end < len(value) and unicodedata.combining(value[end]):
                end += 1
            piece = unicodedata.normalize("NFC", value[start:end]).casefold()
            pieces.append(piece)
            offsets.extend([(start, end)] * len(piece))
            start = end
        return "".join(pieces), offsets

    @classmethod
    def _find_normalised(cls, target, phrase):
        normalised, offsets = cls._normalise_with_offsets(target)
        query, _ = cls._normalise_with_offsets(phrase)
        return sorted(set((offsets[a][0], offsets[b-1][1])
                          for a, b in cls._find_phrase(normalised, query)))

    @classmethod
    def _find_anchor(cls, target, phrase, literal=False):
        matches = cls._find_phrase(target, phrase)
        if matches:
            return matches, "exact"
        if literal:
            return [], "literal"
        matches = cls._find_normalised(target, phrase)
        if matches:
            return matches, "normalised"
        # Trailing punctuation often changes with sentence structure. Keep
        # the matching words, without claiming the punctuation is aligned.
        core = phrase.strip()
        while core and unicodedata.category(core[0]).startswith("P"):
            core = core[1:]
        while core and unicodedata.category(core[-1]).startswith("P"):
            core = core[:-1]
        core = core.strip()
        if core and core != phrase.strip() and any(c.isalpha() for c in core):
            return cls._find_normalised(target, core), "punctuation_relaxed"
        return [], "none"

    @staticmethod
    def _with_whitespace(original: str, translation: str) -> str:
        leading = re.match(r"\s*", original).group()
        trailing = re.search(r"\s*$", original).group()
        return leading + translation.strip() + trailing

    def _report_miss(self, index, segment, target, group, candidate, reason):
        self.formatting_stats["unresolved_anchors"] += 1
        self.formatting_report.append({
            "segment_index": index,
            "source_phrase": group.text.strip(),
            "translated_anchor": candidate,
            "reason": reason,
            "source_paragraph": segment.text,
            "translated_paragraph": target,
            "style_differences": self._style_diff(segment.base, group),
        })

    @staticmethod
    def _append_run(paragraph, text, template, before=None):
        if not text:
            return
        run = paragraph.add_run(text)
        if template._r.rPr is not None:
            run._r.insert(0, deepcopy(template._r.rPr))
        if before is not None:
            before.addprevious(run._r)

    def inject(
        self,
        translations: list[str],
        translate_batch: Optional[Callable[[list[str]], list[str]]] = None,
        progress_callback: Optional[Callable[[str, int, int], None]] = None,
    ):
        if len(translations) != len(self.segments):
            raise ValueError("Translation count does not match segment count")
        if any(not isinstance(t, str) or not t.strip() for t in translations):
            raise ValueError("Empty or invalid translation received")

        self.formatting_report.clear()
        self.formatting_stats.clear()
        self.style_difference_stats.clear()
        self.notation_report.clear()
        jobs = []
        anchor_inputs = []

        def notify(phase, completed, total):
            if progress_callback is not None:
                progress_callback(phase, completed, total)

        # Plan reconstruction before touching the document.
        notify("planning", 0, len(self.segments))
        for index, (segment, translation) in enumerate(zip(self.segments, translations)):
            if index:
                notify("planning", index, len(self.segments))
            if translation.strip() == segment.text.strip():
                self.formatting_stats["unchanged_paragraphs"] += 1
                continue
            target = self._with_whitespace(segment.text, translation)
            missing_notation = self._notation_chars(segment.text) - self._notation_chars(target)
            if missing_notation:
                self.notation_report.append({
                    "segment_index": index,
                    "missing_notation": dict(missing_notation),
                    "source_paragraph": segment.text,
                    "translated_paragraph": target,
                })
            anchors = [g for g in segment.groups if g.style != segment.base.style]
            jobs.append((index, segment, target, anchors))
            for group in anchors:
                phrase = group.text.strip()
                self.style_difference_stats.update(self._style_diff(segment.base, group))
                if self._is_literal_anchor(phrase):
                    self.formatting_stats["literal_anchors"] += 1
                    continue
                if len(self._find_phrase(target, phrase)) == 1:
                    continue
                anchor_inputs.append(phrase)

        notify("planning", len(self.segments), len(self.segments))

        # Translate only distinct non-base styled phrases, using the same backend.
        anchor_inputs = list(dict.fromkeys(anchor_inputs))
        anchor_map = {}
        if translate_batch is not None and anchor_inputs:
            print(f"Translating {len(anchor_inputs)} unique formatting anchors...")
            anchor_outputs = translate_batch(anchor_inputs)
            if len(anchor_outputs) != len(anchor_inputs):
                raise ValueError("Formatting anchor translation count mismatch")
            anchor_map = {
                original: translated.strip()
                for original, translated in zip(anchor_inputs, anchor_outputs)
                if isinstance(translated, str) and translated.strip()
            }
        self.formatting_stats["anchor_requests"] = len(anchor_map)

        notify("reconstruction", 0, len(jobs))
        for completed, (index, segment, target, anchors) in enumerate(jobs):
            if completed:
                notify("reconstruction", completed, len(jobs))
            if not anchors:
                # Same style: one original run is enough; retain paragraph structure.
                chosen = segment.base.template
                for run in segment.runs:
                    run.text = target if run._r is chosen._r else ""
                self.formatting_stats["uniform_paragraphs"] += 1
                continue

            self.formatting_stats["mixed_paragraphs"] += 1
            candidates = []
            for group in anchors:
                phrase = group.text.strip()
                literal = self._is_literal_anchor(phrase)
                candidate = phrase if literal else anchor_map.get(phrase, phrase)
                matches, method = self._find_anchor(target, candidate, literal=literal)
                if len(matches) != 1 and candidate != phrase:
                    original_matches = self._find_phrase(target, phrase)
                    if len(original_matches) == 1:
                        candidate, matches, method = phrase, original_matches, "exact"
                if len(matches) != 1:
                    reason = "phrase not found" if not matches else "ambiguous phrase"
                    self._report_miss(index, segment, target, group, candidate, reason)
                    continue
                start, end = matches[0]
                candidates.append((start, end, group, candidate, method))

            # Reject overlapping matches rather than assigning conflicting styles.
            accepted = []
            for i, (start, end, group, candidate, method) in enumerate(candidates):
                if any(
                    i != j and start < other_end and other_start < end
                    for j, (other_start, other_end, _, _, _) in enumerate(candidates)
                ):
                    self._report_miss(index, segment, target, group, candidate, "overlapping anchor")
                    continue
                accepted.append((start, end, group))
                self.formatting_stats["restored_anchors"] += 1
                self.formatting_stats[f"matched_{method}"] += 1

            # Insert before the first original text run, not at paragraph end.
            # This is essential for islands separated by drawings/tabs/breaks.
            before = segment.runs[0]._r
            cursor = 0
            for start, end, group in sorted(accepted, key=lambda item: item[0]):
                self._append_run(segment.paragraph, target[cursor:start], segment.base.template, before)
                self._append_run(segment.paragraph, target[start:end], group.template, before)
                cursor = end
            self._append_run(segment.paragraph, target[cursor:], segment.base.template, before)
            for run in segment.runs:
                segment.paragraph._p.remove(run._r)

        notify("reconstruction", len(jobs), len(jobs))

    def save(self, output_path: str):
        output_path = Path(output_path)
        if output_path.resolve() == self.input_path.resolve():
            raise ValueError("Cannot overwrite original document")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        self.doc.save(output_path)
        print(f"Saved document to: {output_path}")
