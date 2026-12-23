"""Real conversion and preparation tests; no Ollama or Word installation."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pymupdf
from docx import Document
from docx.enum.table import WD_ROW_HEIGHT_RULE
from docx.enum.text import WD_LINE_SPACING
from docx.shared import Pt
from document.pdf_converter import PDFInputError, convert_pdf, prepare_for_translation


class PDFConversionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / "source.pdf"
        self.converted = self.root / "converted.docx"
        self.prepared = self.root / "prepared.docx"

    def tearDown(self):
        self.temp.cleanup()

    def make_pdf(self, lines):
        with pymupdf.open() as doc:
            p = doc.new_page(width=500,height=700)
            for i,line in enumerate(lines):
                p.insert_text((50,70+i*45),line,fontsize=12)
            doc.save(self.source)

    def test_real_conversion_preserves_text(self):
        self.make_pdf(["The model works.", "Another paragraph."])
        report = convert_pdf(self.source,self.converted)
        self.assertEqual(report["source_pages"],1)
        self.assertEqual(report["source_character_coverage"],1)
        self.assertFalse(report["coverage_below_minimum"])
        self.assertIn("The model works.", "\n".join(p.text for p in Document(self.converted).paragraphs))
        prior=self.converted.read_bytes()
        prepare_for_translation(self.converted,self.prepared)
        self.assertEqual(prior,self.converted.read_bytes())
        self.assertIn("Another paragraph.", "\n".join(p.text for p in Document(self.prepared).paragraphs))

    def test_reflow_preserves_words(self):
        doc=Document()
        p=doc.add_paragraph("The model ")
        p.paragraph_format.line_spacing=Pt(15)
        p.paragraph_format.line_spacing_rule=WD_LINE_SPACING.EXACTLY
        p.add_run().add_break()
        p.add_run("works.")
        t=doc.add_table(rows=1,cols=1)
        t.rows[0].height=Pt(12);t.rows[0].height_rule=WD_ROW_HEIGHT_RULE.EXACTLY
        t.cell(0,0).text="Table text."
        doc.save(self.converted)
        stats=prepare_for_translation(self.converted,self.prepared)
        self.assertEqual(stats["joined_visual_line_breaks"],1)
        self.assertEqual(stats["relaxed_line_heights"],1)
        self.assertEqual(stats["relaxed_table_row_heights"],1)
        d=Document(self.prepared)
        self.assertEqual(d.paragraphs[0].text,"The model works.")
        self.assertEqual(d.tables[0].cell(0,0).text,"Table text.")

    def test_multilingual_conversion(self):
        with pymupdf.open() as doc:
            p=doc.new_page(width=500,height=700)
            p.insert_text((50,80),"中国经济发展",fontname="china-s",fontsize=16)
            p.insert_font(fontname="TestRussian",fontbuffer=pymupdf.Font("helv").buffer)
            p.insert_text((50,160),"Экономика России",fontname="TestRussian",fontsize=16)
            doc.save(self.source)
        report=convert_pdf(self.source,self.converted)
        self.assertGreaterEqual(report["source_character_coverage"],.98)
        text="\n".join(p.text for p in Document(self.converted).paragraphs)
        self.assertIn("中国经济发展",text)
        self.assertIn("Экономика России",text)

    def test_tables_images_and_multiple_pages(self):
        with pymupdf.open() as d:
            p=d.new_page(width=500,height=700)
            p.insert_text((50,50),"Table and image report",fontsize=16)
            for x in (50,200,350):
                p.draw_line((x,100),(x,180),color=(0,0,0))
            for y in (100,140,180):
                p.draw_line((50,y),(350,y),color=(0,0,0))
            for x,y,text in [(60,125,"Country"),(210,125,"Growth"),(60,165,"Vietnam"),(210,165,"5 percent")]:
                p.insert_text((x,y),text,fontsize=12)
            pix=pymupdf.Pixmap(pymupdf.csRGB,pymupdf.IRect(0,0,16,16),False)
            pix.clear_with(125)
            p.insert_image(pymupdf.Rect(50,210,180,340),pixmap=pix)
            p=d.new_page(width=500,height=700)
            p.insert_text((50,60),"Second page",fontsize=16)
            d.save(self.source)
        report=convert_pdf(self.source,self.converted)
        self.assertEqual(report["source_pages"],2)
        self.assertEqual(report["source_character_coverage"],1)
        doc=Document(self.converted)
        self.assertEqual(len(doc.tables),1)
        self.assertEqual(doc.tables[0].cell(1,0).text,"Vietnam")
        self.assertEqual(len(doc.inline_shapes),1)
        self.assertIn("Second page","\n".join(p.text for p in doc.paragraphs))

    def test_blank_pdf(self):
        self.make_pdf([])
        with self.assertRaisesRegex(PDFInputError,"OCR"):
            convert_pdf(self.source,self.converted)
        self.assertFalse(self.converted.exists())

    def test_conversion_loss_is_reported(self):
        self.make_pdf(["Original long paragraph with substantial content."])
        class LossyConverter:
            def __init__(self,*args): pass
            def convert(self,path,**kwargs):
                doc=Document();doc.add_paragraph("x");doc.save(path)
            def close(self): pass
        with patch("pdf2docx.Converter",LossyConverter):
            report=convert_pdf(self.source,self.converted)
        self.assertTrue(report["coverage_below_minimum"])
        self.assertTrue(report["coverage_warning"])
        self.assertTrue(self.converted.exists())
