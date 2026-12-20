"""Integration tests: no GPU, internet, or Ollama required."""
import io
import threading
import time
import tempfile
import unittest
from pathlib import Path
from docx import Document
from fastapi.testclient import TestClient
from server import create_app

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
                  "Hello": "Xin chào", "World": "Thế giới", "BLOCK": "Đã xử lý"}.get(text, "Bản dịch "+text)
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
