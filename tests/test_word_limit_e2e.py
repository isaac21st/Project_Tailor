"""A Jotform box's own word limit reaches the draft (Jump Associates, 2026-12-08: "0/30" counters, 58-70 word drafts).
The page is built like Jotform's: the counter is a span "<id>-limit" with data-limit and type="Words"."""
from __future__ import annotations

import http.server
import json
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import uvicorn  # noqa: E402
from ext_helpers import start_or_clean_up  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402
from test_fill_answers import Scripted  # noqa: E402
from test_jump_form import LONG  # noqa: E402
from test_workday_experience_e2e import EXT, PROFILE, free_port  # noqa: E402

from tailor.config import Settings, apply_environment, load_settings  # noqa: E402
from tailor.fill.profile import Experience, YearMonth  # noqa: E402
from tailor.server.app import create_app  # noqa: E402

TOKEN = "word-limit-token"
HOST = "form.jotform.test"
PAGE = """<!doctype html><html><head><title>Analyst Application</title></head><body><form>
<li class="form-line"><label id="label_3" for="input_3">First Name<span>*</span></label><input id="input_3" name="q3_first" required></li>
<li class="form-line"><label id="label_4" for="input_4">Last Name<span>*</span></label><input id="input_4" name="q4_last" required></li>
<li class="form-line"><label id="label_5" for="input_5">Email<span>*</span></label><input id="input_5" type="email" name="q5_email" required></li>
<li class="form-line"><label id="label_47" for="input_47">Why are you interested in this role at Acme? *</label>
<div class="form-textarea-limit"><span><textarea id="input_47" class="form-textarea" name="q47_whyAre" required aria-labelledby="label_47"></textarea>
<div class="form-textarea-limit-indicator"><span data-limit="30" type="Words" data-minimum="-1" id="input_47-limit">0/30</span></div></span></div></li>
<div class="field"><label for="why2">What would you bring to the team?</label>
<textarea id="why2" name="why2" required aria-describedby="why2-count"></textarea>
<small id="why2-count">0 of 20 words</small></div>
<button type="submit" id="submit">Submit</button></form>
<script>document.querySelector('form').addEventListener('submit', (e) => { e.preventDefault(); window.__submitted = true; });</script>
</body></html>"""


class _Site(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        data = PAGE.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


class WordLimitE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls.tmp.name)
        settings = Settings(data_dir=tmp / "data")
        settings.ensure_dirs()
        pdf = settings.output_dir / "current_resume.pdf"
        pdf.write_bytes(b"%PDF-1.4\n% e2e test resume\n")
        person = PROFILE.model_copy(update={"experience": [Experience(
            employer="Acme Corp", title="Analyst", start=YearMonth(year=2024, month=1), current=True,
            bullets=["Cut reporting time by 40% with a new dashboard", "Led a 5-person team across 3 offices"])]})
        cls.api_port, cls.site_port = free_port(), free_port()
        app = create_app(settings, Scripted(LONG), person, TOKEN, pdf)
        cls.api = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=cls.api_port, log_level="error"))
        threading.Thread(target=cls.api.run, daemon=True).start()
        cls.site = http.server.ThreadingHTTPServer(("127.0.0.1", cls.site_port), _Site)
        threading.Thread(target=cls.site.serve_forever, daemon=True).start()
        while not cls.api.started:
            pass
        ext = tmp / "ext"
        shutil.copytree(EXT, ext)
        manifest = json.loads((ext / "manifest.json").read_text(encoding="utf-8"))
        manifest["host_permissions"].append(f"http://127.0.0.1:{cls.api_port}/*")
        manifest["content_scripts"][0]["matches"].append(f"http://{HOST}/*")
        (ext / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        apply_environment(load_settings())
        cls.pw = sync_playwright().start()
        cls.ctx = cls.pw.chromium.launch_persistent_context(
            str(tmp / "chrome"), channel="chromium", headless=True,
            args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}", f"--host-resolver-rules=MAP {HOST} 127.0.0.1"])
        sw = start_or_clean_up(cls, cls.ctx, cls.pw, lambda: (setattr(cls.api, "should_exit", True), cls.site.shutdown(), cls.tmp.cleanup()))
        sw.evaluate("cfg => chrome.storage.local.set(cfg)", {"backendUrl": f"http://127.0.0.1:{cls.api_port}", "token": TOKEN})

    @classmethod
    def tearDownClass(cls):
        cls.ctx.close()
        cls.pw.stop()
        cls.api.should_exit = True
        cls.site.shutdown()
        cls.tmp.cleanup()

    def test_the_draft_fits_the_boxs_word_limit(self):
        page = self.ctx.new_page()
        page.goto(f"http://{HOST}:{self.site_port}/262715079401152")
        page.wait_for_selector("#tailor-panel-host", state="attached", timeout=15000)
        page.evaluate("() => document.querySelector('#tailor-panel-host').shadowRoot.getElementById('fill').click()")
        page.wait_for_function("() => document.getElementById('input_47').value.length > 10 && "
                               "document.getElementById('why2').value.length > 10", timeout=90000)
        text = page.input_value("#input_47")
        other = page.input_value("#why2")
        submitted = page.evaluate("() => !!window.__submitted")
        page.close()
        self.assertLessEqual(len(text.split()), 30, text)
        self.assertLessEqual(len(other.split()), 20, other)  # another site's counter style: "0 of 20 words"
        self.assertFalse(submitted)


if __name__ == "__main__":
    unittest.main()
