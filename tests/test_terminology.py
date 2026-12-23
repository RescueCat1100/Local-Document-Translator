import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from models.hunyuan import HunyuanTranslator
from utils.terminology import Terminology, TerminologyError
from utils.translation_cache import SQLiteTranslationCache


class TerminologyTests(unittest.TestCase):
    def test_english_rules_and_no_global_replacement(self):
        glossary = Terminology.load("en","vi")
        text, report = glossary.apply("The South China Sea and Paracel Islands.",
                                     "Biển Nam Trung Hoa và quần đảo Tây Sa.")
        self.assertEqual(text, "Biển Đông và quần đảo Hoàng Sa.")
        self.assertEqual(report["matched"],2)
        self.assertEqual(len(report["corrections"]),2)
        self.assertFalse(report["missing"])
        unrelated, report = glossary.apply("A different topic.", "Biển Nam Trung Hoa")
        self.assertEqual(unrelated, "Biển Nam Trung Hoa")
        self.assertEqual(report["matched"],0)

    def test_chinese_exclusions_and_longest_match(self):
        glossary = Terminology.load("zh","vi")
        self.assertEqual(glossary.matches("佛山市南海区"),[])
        matches = glossary.matches("南中国海和南海以及西沙群岛")
        self.assertEqual([x.surface for x in matches],["南中国海","南海","西沙群岛"])
        text, report = glossary.apply("南海和西沙群岛","Biển Nam Trung Quốc và quần đảo Tây Sa")
        self.assertEqual(text,"Biển Đông và quần đảo Hoàng Sa")
        self.assertFalse(report["missing"])

    def test_russian_inflection_and_missing(self):
        glossary = Terminology.load("ru","vi")
        text, report = glossary.apply("в Южно-Китайском море", "ở vùng biển phía nam")
        self.assertEqual(text,"ở vùng biển phía nam")
        self.assertEqual(report["missing"][0]["preferred"],"Biển Đông")
        fixed,report=glossary.apply("Южно-Китайского моря","Biển Nam Trung Hoa")
        self.assertEqual(fixed,"Biển Đông")

    def test_political_terms_distinct(self):
        glossary=Terminology.load("en","vi")
        matches=glossary.matches("one-China policy and one-China principle")
        self.assertEqual([m.entry.target for m in matches],["chính sách một Trung Quốc","nguyên tắc một Trung Quốc"])
        self.assertFalse(glossary.matches("South China Seaside"))
        self.assertFalse(Terminology.load("vi","en").entries)

    def test_prompts_and_standalone_correction(self):
        t=HunyuanTranslator("en","vi")
        plain=t.prepare_prompt("Hello")
        self.assertNotIn("Reference the following",plain)
        prompt=t.prepare_prompt("South China Sea and the model")
        self.assertIn("South China Sea translates to Biển Đông",prompt)
        self.assertNotIn("Paracel Islands",prompt)
        self.assertIn("南海 翻译成 Biển Đông",HunyuanTranslator("zh","vi").prepare_prompt("南海问题"))
        with patch.object(t,"_translate_raw",return_value="Biển Nam Trung Hoa") as raw:
            self.assertEqual(t.translate("South China Sea"),"Biển Đông")
            self.assertEqual(t.translate("South China Sea"),"Biển Đông")
            self.assertEqual(raw.call_count,1)

    def test_same_cache_different_glossary(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)
            file=path/"en_vi.json"
            def load(target,aliases):
                file.write_text(json.dumps([{"source":["South China Sea"],"target":target,"avoid":aliases}],
                                          ensure_ascii=False),encoding="utf-8")
                return Terminology.load("en","vi",path)
            t=HunyuanTranslator("en","vi")
            t.set_terminology(load("Biển Đông",["Biển Nam Trung Hoa"]))
            with SQLiteTranslationCache(path/"cache.db",{"revision":1},t.prepare_prompt) as cache:
                cache["South China Sea"]="Biển Nam Trung Hoa"
                cache["Unrelated"]="Không liên quan"
                self.assertEqual(cache.get("South China Sea"),"Biển Nam Trung Hoa")
                t.set_terminology(load("Biển Đông",["Biển Nam Trung Hoa","Biển Nam Trung Quốc"]))
                self.assertEqual(cache.get("South China Sea"),"Biển Nam Trung Hoa")
                t.set_terminology(load("Tên mới",[]))
                self.assertIsNone(cache.get("South China Sea"))
                self.assertEqual(cache.get("Unrelated"),"Không liên quan")

    def test_term_does_not_split(self):
        t=HunyuanTranslator("en","vi",max_input_tokens=420)
        source="Some introductory text " * 9 + "South China Sea is mentioned."
        chunks=t.split_text(source)
        self.assertTrue(any("South China Sea" in c for c in chunks))
        self.assertTrue(all(t.count_tokens(c)<=420 for c in chunks))
        self.assertEqual(" ".join(" ".join(chunks).split())," ".join(source.split()))

    def test_invalid_glossary(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/"en_vi.json"
            p.write_text(json.dumps([{"source":["a"],"target":"x"},{"source":["A"],"target":"y"}]))
            with self.assertRaises(TerminologyError):
                Terminology.load("en","vi",tmp)
