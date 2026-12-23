"""Convert native PDF into an editable Word document before translation.

Conversion quality is checked independently; DOCX translation and verification
remain the responsibility of the existing Word pipeline.
"""
from collections import Counter
from pathlib import Path
from zipfile import ZipFile
import json
import unicodedata

import pymupdf
from docx import Document
from docx.oxml.ns import qn

from config import MAX_EXPANDED_BYTES
MAX_PAGES = 500


class PDFInputError(ValueError):
    """An input/conversion failure with a user-safe explanation."""


# An estimate, not a semantic comparison. Enforce a conservative lower limit
# and warn about smaller losses. Compare source versus editable Word body.
MIN_COVERAGE = .80
WARN_COVERAGE = .98


def _characters(text):
    return Counter(c for c in unicodedata.normalize("NFKC", text)
                   if c.isalnum())


def _inspect_pdf(source):
    try:
        with pymupdf.open(source) as document:
            if not document.is_pdf or document.needs_pass or document.is_encrypted:
                raise PDFInputError("Expected an unencrypted PDF.")
            if document.is_repaired:
                raise PDFInputError("Damaged PDF: repair it before translating.")
            if not 0 < len(document) <= MAX_PAGES:
                raise PDFInputError(f"PDF must have 1–{MAX_PAGES} pages.")
            if document.get_sigflags() > 0:
                raise PDFInputError("Signed PDFs are not supported.")
            source_chars = Counter()
            without_native_text = []
            for page in document:
                chars = _characters(page.get_text())
                if not chars:
                    without_native_text.append(page.number+1)
                source_chars.update(chars)
            if not source_chars:
                raise PDFInputError("No native text found. Scanned PDFs need OCR, which is not implemented.")
            return len(document), source_chars, without_native_text
    except PDFInputError:
        raise
    except (RuntimeError, ValueError, OSError) as error:
        raise PDFInputError("Could not inspect the PDF. Check that it is valid.") from error


def _open_converted(path):
    # The result is generated locally, but can still be malformed or huge.
    with ZipFile(path) as package:
        members = package.infolist()
        if len(members) > 10000 or sum(m.file_size for m in members) > MAX_EXPANDED_BYTES:
            raise PDFInputError("Converted Word document exceeds the size limit.")
        if package.testzip() is not None:
            raise PDFInputError("Converted Word document is damaged.")
    return Document(path)


def _body_chars(document):
    # Count all editable body text, including text in tables. This cannot
    # prove correct reading order or identify text represented only as images.
    return _characters(" ".join(node.text or "" for node in
                                 document.element.body.xpath(".//w:t")))


def convert_pdf(source, destination):
    """Convert with pdf2docx (local CPU), retaining the original PDF.

    Return a coverage report. Raise on a complete/large loss rather than
    passing a deceptively complete-looking Word document to the translator.
    """
    source, destination = Path(source), Path(destination)
    if source.suffix.lower() != ".pdf" or destination.suffix.lower() != ".docx":
        raise ValueError("Expected PDF input and DOCX output")
    if destination.exists():
        raise ValueError("Conversion destination already exists")
    pages, original, empty_pages = _inspect_pdf(source)

    try:
        from pdf2docx import Converter
    except ImportError as error:
        raise PDFInputError("PDF-to-Word converter is unavailable. Install requirements.txt.") from error

    converter = None
    try:
        converter = Converter(str(source))
        # Stop on page-level exceptions; the library's default may continue.
        converter.convert(str(destination), multi_processing=False,
                          ignore_page_error=False, raw_exceptions=True)
        doc = _open_converted(destination)
        converted = _body_chars(doc)
        original_count = sum(original.values())
        matched = sum((original & converted).values())
        coverage = matched / original_count
        extra = sum((converted-original).values()) / original_count
        report = {
            "converter": "pdf2docx",
            "source_pages": pages,
            "pages_without_native_text": empty_pages,
            "source_alphanumeric_characters": original_count,
            "converted_alphanumeric_characters": sum(converted.values()),
            "source_character_coverage": round(coverage, 4),
            "extra_character_ratio": round(extra, 4),
            "coverage_warning": coverage < WARN_COVERAGE or extra > .02,
            "coverage_below_minimum": coverage < MIN_COVERAGE,
            "converted_paragraphs": len(doc.element.body.xpath(".//w:p")),
            "converted_tables": len(doc.element.body.xpath(".//w:tbl")),
            "converted_inline_images": len(doc.inline_shapes),
        }
        # The caller stores the report before deciding whether to proceed.
        return report
    except PDFInputError:
        destination.unlink(missing_ok=True)
        raise
    except Exception as error:
        destination.unlink(missing_ok=True)
        raise PDFInputError("PDF-to-Word conversion failed. Try opening it in Word manually.") from error
    finally:
        if converter is not None:
            converter.close()


def prepare_for_translation(source, destination):
    """Make a separate reflow-friendly copy, never alter the raw conversion."""
    source, destination = Path(source), Path(destination)
    if source.resolve() == destination.resolve() or destination.exists():
        raise ValueError("Use a new path for the prepared Word document")
    doc = _open_converted(source)
    stats = Counter()
    body = doc.element.body
    # A converted PDF is commonly given exact line heights to mimic the PDF.
    # Let Word grow tall lines and table rows rather than clip translations.
    for spacing in body.xpath(".//w:pPr/w:spacing"):
        if spacing.get(qn("w:lineRule")) == "exact":
            spacing.set(qn("w:lineRule"), "atLeast")
            stats["relaxed_line_heights"] += 1
    for height in body.xpath(".//w:trPr/w:trHeight"):
        if height.get(qn("w:hRule")) == "exact":
            height.set(qn("w:hRule"), "atLeast")
            stats["relaxed_table_row_heights"] += 1

    # pdf2docx can encode visual line wraps as soft breaks. Only remove a
    # break in a plain body paragraph when both adjacent text runs have the
    # same style and the text looks like a continuation. Keep headings,
    # tables, page breaks, lists and ambiguous/intentional breaks intact.
    for paragraph in body.xpath("./w:p"):
        if paragraph.xpath("./w:pPr/w:numPr"):
            continue
        runs = paragraph.xpath("./w:r")
        if any(node.tag not in {qn("w:pPr"), qn("w:r")} for node in paragraph):
            continue
        if any(child.tag not in {qn("w:rPr"), qn("w:t"), qn("w:br")}
               for run in runs for child in run):
            continue
        for i, run in enumerate(runs):
            breaks = run.xpath("./w:br")
            if len(breaks) != 1 or breaks[0].get(qn("w:type"), "textWrapping") != "textWrapping":
                continue
            if run.xpath("./w:t") or i == 0 or i == len(runs)-1:
                continue
            left, right = runs[i-1], runs[i+1]
            left_text = "".join(x.text or "" for x in left.xpath("./w:t"))
            right_text = "".join(x.text or "" for x in right.xpath("./w:t"))
            if not left_text.strip() or not right_text.strip():
                continue
            lpr,rpr = left.find(qn("w:rPr")),right.find(qn("w:rPr"))
            def signature(pr):
                return None if pr is None else tuple((x.tag,tuple(sorted(x.attrib.items()))) for x in pr)
            if signature(lpr) != signature(rpr):
                continue
            a,b = left_text.rstrip()[-1],right_text.lstrip()[0]
            cjk = lambda c: "\u3400" <= c <= "\u9fff"
            if not ((a.isalpha() and b.islower()) or (cjk(a) and cjk(b))):
                continue
            run.remove(breaks[0])
            # Put the separator in the preceding styled run; an unstyled
            # spacer run could otherwise create a formatting anchor.
            if not (cjk(a) and cjk(b)) and not (left_text[-1].isspace() or right_text[0].isspace()):
                last = left.xpath("./w:t")[-1]
                last.text = (last.text or "") + " "
                last.set(qn("xml:space"), "preserve")
            if not run.xpath("./w:t"):
                paragraph.remove(run)
            stats["joined_visual_line_breaks"] += 1
    # Structural edits must not lose lexical characters.
    original = _body_chars(_open_converted(source))
    if _body_chars(doc) != original:
        raise PDFInputError("Preparing the Word document changed its text.")
    doc.save(destination)
    return dict(stats)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Convert PDF to DOCX without translating")
    parser.add_argument("input")
    parser.add_argument("output")
    args = parser.parse_args()
    data = convert_pdf(args.input, args.output)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    if data["coverage_below_minimum"]:
        print("WARNING: Large text loss detected. Review the conversion before translating.")
