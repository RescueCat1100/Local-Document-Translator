"""Integration tests: no GPU, internet, or Ollama required."""
import io
import json
from uuid import uuid4
import pymupdf as pdf
import threading
import time
import tempfile
import unittest
from pathlib import Path
from docx import Document
from fastapi.testclient import TestClient
from server import create_app
from utils.job_output import sha256_file

class FakeTranslator:
    entered = threading.Event()
    release = threading.Event()
    release.set()
    calls = 0

    def __init__(self, **kwargs):
        self.model_name = "fake-model"
        self.num_ctx = kwargs["num_ctx"]
        self.num_predict = kwargs["num_predict"]
        self.cache = {}
        self.failed_translations = {}

    def prepare_prompt(self, text):
        return text

    def translate(self, text):
        cached = self.cache.get(text)
        if cached is not None:
            return cached
        if text == "BLOCK":
            self.entered.set()
            if not self.release.wait(timeout=5):
                raise RuntimeError("Test gate timed out")
        if text == "FAIL":
            self.failed_translations[text] = "simulated failure"
            return text
        type(self).calls += 1
        result = {"The model works.": "Mô hình hoạt động.", "model": "mô hình",
                  "Hello": "Xin chào", "World": "Thế giới", "BLOCK": "Đã xử lý",
                  "South China Sea": "Biển Nam Trung Hoa", "East China Sea": "Vùng biển phía đông"}.get(text, "Bản dịch "+text)
        self.cache[text] = result
        return result

def make_doc(text=None):
    doc = Document()
    if text:
        doc.add_paragraph(text)
    else:
        p = doc.add_paragraph("The "); p.add_run("model").bold=True; p.add_run(" works.")
        doc.add_paragraph("Hello\tWorld")
        doc.add_table(1,1).cell(0,0).text="Hello"
    buffer = io.BytesIO();doc.save(buffer);return buffer.getvalue()

class WebTests(unittest.TestCase):
    def setUp(self):
        FakeTranslator.calls=0
        FakeTranslator.entered.clear();FakeTranslator.release.set()
        self.tmp=tempfile.TemporaryDirectory()
        self.root=Path(self.tmp.name)
        app=create_app(jobs_root=self.root/"jobs",cache_path=self.root/"cache.db",
                       translator_factory=FakeTranslator,max_pending=1,allowed_hosts=("testserver",))
        self.client=TestClient(app)
        self.client.__enter__()

    def tearDown(self):
        FakeTranslator.release.set()
        self.client.__exit__(None,None,None)
        self.tmp.cleanup()

    def submit(self,text=None,name="report.docx"):
        return self.client.post("/api/jobs",files={"file":(name,make_doc(text),"application/octet-stream")},
                                data={"source_lang":"en","target_lang":"vi","model_key":"hy-1.8b-q8"})

    def wait(self,id):
        deadline=time.monotonic()+7
        while time.monotonic()<deadline:
            j=self.client.get("/api/jobs/"+id).json()
            if j["status"] in {"completed","completed_with_warnings","failed","cancelled"}:
                return j
            time.sleep(.02)
        self.fail("Job timed out")

    def test_success_and_cache(self):
        self.assertEqual(self.client.get("/").status_code,200)
        self.assertEqual(self.client.get("/static/app.js").status_code,200)
        self.assertEqual(self.client.get("/api/models").status_code,200)
        response=self.submit(name="Technical report.docx")
        self.assertEqual(response.status_code,202,response.text)
        id=response.json()["job_id"]
        final=self.wait(id)
        self.assertEqual(final["status"],"completed",final)
        self.assertEqual(final["progress"]["overall_percent"],100)
        output=self.client.get(final["download"]["url"])
        self.assertEqual(output.status_code,200,output.text[:100] if output.status_code!=200 else "")
        self.assertIn("Technical%20report_vi.docx",output.headers["content-disposition"])
        d=Document(io.BytesIO(output.content))
        self.assertEqual(d.paragraphs[0].text,"Mô hình hoạt động.")
        self.assertTrue(any(r.bold and r.text.lower()=="mô hình" for r in d.paragraphs[0].runs))
        self.assertEqual(d.paragraphs[1].text,"Xin chào\tThế giới")
        self.assertEqual(d.tables[0].cell(0,0).text,"Xin chào")
        again=self.wait(self.submit().json()["job_id"])
        self.assertEqual(again["cache"]["misses"],0)
        self.assertNotEqual(again["job_id"],id)
        self.assertNotIn("sha256",str(final))
        path=self.root/"jobs"/id/"result"/"translated.docx"
        with path.open("ab") as f:f.write(b"tamper")
        self.assertEqual(self.client.get(final["download"]["url"]).status_code,409)

    def test_queue_and_cancel(self):
        FakeTranslator.release.clear()
        first=self.submit("BLOCK").json()["job_id"]
        self.assertTrue(FakeTranslator.entered.wait(4))
        second=self.submit("Hello").json()["job_id"]
        self.assertEqual(self.client.get("/api/jobs/"+second).json()["queue_position"],1)
        self.assertEqual(self.submit("World").status_code,503)
        self.assertEqual(self.client.get("/api/jobs/"+second+"/download").status_code,409)
        self.assertEqual(self.client.post("/api/jobs/"+second+"/cancel").json()["status"],"cancelled")
        third=self.submit("World").json()["job_id"]
        self.assertEqual(self.client.post("/api/jobs/"+first+"/cancel").status_code,200)
        FakeTranslator.release.set()
        self.assertEqual(self.wait(first)["status"],"cancelled")
        self.assertEqual(self.wait(third)["status"],"completed")

    def test_legacy_pdf_download(self):
        # Simulate an already completed native-PDF job from both older
        # manifest schemas. Do not invoke a native PDF translation.
        for output_type_present in (False, True):
            job_id=uuid4().hex
            root=self.root/"jobs"/job_id
            (root/"result").mkdir(parents=True)
            path=root/"result"/"translated.pdf"
            with pdf.open() as doc:
                doc.new_page().insert_text((50,70),"Previously completed.")
                doc.save(path)
            manifest={"job_id":job_id,"status":"completed","document_type":"pdf",
                      "original_name":"Legacy.pdf","source_lang":"en","target_lang":"vi",
                      "result":{"filename":"translated.pdf","download_name":"Legacy_vi.pdf",
                                "size_bytes":path.stat().st_size,"sha256":sha256_file(path)}}
            if output_type_present:
                manifest.update(output_type="pdf",pdf_mode="native")
            (root/"manifest.json").write_text(json.dumps(manifest),encoding="utf-8")
            final=self.client.get("/api/jobs/"+job_id).json()
            response=self.client.get(final["download"]["url"])
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.headers["content-type"],"application/pdf")
            self.assertIn("Legacy_vi.pdf",response.headers["content-disposition"])
            self.assertEqual(response.content,path.read_bytes())
            with path.open("ab") as f:
                f.write(b"tamper")
            self.assertEqual(self.client.get(final["download"]["url"]).status_code,409)

    def test_pdf_to_word_and_cache(self):
        with pdf.open() as d:
            page=d.new_page(width=500,height=700)
            page.insert_text((50,70),"The model works.",fontsize=16)
            payload=d.tobytes()
        response=self.client.post("/api/jobs", files={"file":("Report.PDF",payload,"application/pdf")},
                                  data={"source_lang":"en","target_lang":"vi"})
        self.assertEqual(response.status_code,202,response.text)
        final=self.wait(response.json()["job_id"])
        self.assertEqual(final["status"],"completed",final)
        self.assertEqual(final["document_type"],"pdf")
        self.assertEqual(final["output_type"],"docx")
        self.assertNotIn("pdf_mode",final)
        response=self.client.get(final["download"]["url"])
        self.assertEqual(response.status_code,200)
        self.assertIn("wordprocessingml",response.headers["content-type"])
        self.assertIn("Report_vi.docx",response.headers["content-disposition"])
        doc=Document(io.BytesIO(response.content))
        self.assertIn("Mô hình hoạt động.","\n".join(p.text for p in doc.paragraphs))
        job_dir=self.root/"jobs"/final["job_id"]
        self.assertTrue((job_dir/"input"/"source.pdf").exists())
        self.assertTrue((job_dir/"input"/"converted.docx").exists())
        self.assertTrue((job_dir/"input"/"prepared.docx").exists())
        self.assertTrue((job_dir/"reports"/"conversion_report.json").exists())
        self.assertFalse((job_dir/"result"/"translated.pdf").exists())
        again=self.client.post("/api/jobs",files={"file":("Report.pdf",payload)},
                               data={"source_lang":"en","target_lang":"vi"})
        self.assertEqual(again.status_code,202)
        repeated=self.wait(again.json()["job_id"])
        self.assertEqual(repeated["cache"]["misses"],0)
        self.assertEqual(repeated["output_type"],"docx")
        self.assertEqual(self.client.post("/api/jobs",files={"file":("wrong.pdf",b"invalid")}).status_code,400)
        path=job_dir/"result"/"translated.docx"
        with path.open("ab") as f:
            f.write(b"tamper")
        self.assertEqual(self.client.get(final["download"]["url"]).status_code,409)

    def test_no_mode_selector_or_api_field(self):
        html=self.client.get("/").text
        js=self.client.get("/static/app.js").text
        self.assertNotIn("pdf-mode",html)
        self.assertNotIn("pdf-mode",js)
        schema=self.client.get("/openapi.json").json()
        operation=schema["paths"]["/api/jobs"]["post"]
        self.assertNotIn("pdf_mode",json.dumps(operation))
        body=operation["requestBody"]["content"]["multipart/form-data"]["schema"]
        name=body["$ref"].rsplit("/",1)[-1]
        self.assertNotIn("pdf_mode",schema["components"]["schemas"][name]["properties"])

    def test_terminology_in_document_and_report(self):
        response=self.submit("South China Sea")
        final=self.wait(response.json()["job_id"])
        self.assertEqual(final["status"],"completed",final)
        self.assertEqual(final["terminology_summary"]["corrections"],1)
        output=self.client.get(final["download"]["url"])
        self.assertEqual(Document(io.BytesIO(output.content)).paragraphs[0].text,"Biển Đông")
        report=json.loads((self.root/"jobs"/final["job_id"]/"reports"/"terminology_report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["records"][0]["corrections"][0]["to"],"Biển Đông")
        response=self.submit("East China Sea")
        review=self.wait(response.json()["job_id"])
        self.assertEqual(review["status"],"completed_with_warnings",review)
        self.assertEqual(review["warnings"]["terminology_missing"],1)

    def test_pdf_without_native_text(self):
        with pdf.open() as d:
            p=d.new_page()
            p.draw_rect(pdf.Rect(30,30,150,150))
            payload=d.tobytes()
        response=self.client.post("/api/jobs",files={"file":("scan.pdf",payload)})
        self.assertEqual(response.status_code,202)
        final=self.wait(response.json()["job_id"])
        self.assertEqual(final["status"],"failed")
        self.assertIn("OCR",final["error"])
        self.assertNotIn("download",final)

    def test_failed_and_bad_upload(self):
        bad=self.client.post("/api/jobs",files={"file":("fake.docx",b"not zip")})
        self.assertEqual(bad.status_code,400)
        self.assertEqual(self.submit(name="report.pdf").status_code,400)
        self.assertEqual(self.client.post("/api/jobs",files={"file":("x.docx",make_doc())},
                                          headers={"Origin":"http://evil.example"}).status_code,403)
        failed=self.wait(self.submit("FAIL").json()["job_id"])
        self.assertEqual(failed["status"],"failed")
        self.assertNotIn("download",failed)
        self.assertEqual(self.client.get("/api/jobs/"+failed["job_id"]+"/download").status_code,409)

if __name__=="__main__":
    unittest.main()
