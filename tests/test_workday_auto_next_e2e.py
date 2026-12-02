"""Workday, step after step by itself (2026-11-23, the person: "for workday we could have project tailor hit next page or
step for me"). A made-up Workday application (one page whose script swaps the steps, Workday's progress bar and its
footer "Save and Continue" button): Tailor fills My Information, presses Save and Continue, fills Application
Questions, presses it again, and stops at Review. Submit is never pressed."""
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
from test_workday_experience_e2e import EXT, PROFILE, free_port  # noqa: E402

from tailor.config import Settings, apply_environment, load_settings  # noqa: E402
from tailor.llm import StubClient  # noqa: E402
from tailor.server.app import create_app  # noqa: E402

TOKEN = "wd-next-token"
HOST = "acme.wd5.myworkdayjobs.com"
SUBMITS: list[str] = []


def field(fid: str, label: str, required: bool = True) -> str:
    star = "*" if required else ""
    return (f'<div data-automation-id="formField-{fid}"><label for="{fid}">{label}{star}</label>'
            f'<input id="{fid}" data-automation-id="{fid}" {"aria-required=true" if required else ""}></div>')


def radio_q(fid: str, question: str) -> str:
    return (f'<fieldset data-automation-id="formField-{fid}"><legend>{question}*</legend>'
            f'<label><input type="radio" name="{fid}" value="Yes" aria-required="true">Yes</label>'
            f'<label><input type="radio" name="{fid}" value="No">No</label></fieldset>')


STEPS = [
    ("My Information", field("legalNameSection_firstName", "First Name") + field("legalNameSection_lastName", "Last Name")
     + field("email", "Email Address") + field("phone-number", "Phone Number")),
    ("Application Questions", radio_q("workAuth", "Are you legally authorized to work in the United States?")
     + radio_q("sponsor", "Will you now or in the future require sponsorship for employment visa status?")),
    ("Review", "<h2>Review</h2><p>Check your application.</p>"),
]

PAGE = """<!doctype html><html><head><title>Apply - Workday</title></head><body>
<div data-automation-id="applyFlowPage"><div data-automation-id="progressBar">
<div data-automation-id="progressBarActiveStep" id="active"></div></div><div id="step"></div></div>
<div data-automation-id="pageFooter"><button type="button" data-automation-id="pageFooterBackButton" id="back">Back</button>
<button type="button" data-automation-id="pageFooterNextButton" id="next">Save and Continue</button></div>
<script>
const STEPS = %s; let at = 0;
function show() {
  document.getElementById('active').textContent = `current step ${at + 1} of ${STEPS.length} ${STEPS[at][0]}`;
  document.getElementById('step').innerHTML = STEPS[at][1];
  const next = document.getElementById('next');
  if (at === STEPS.length - 1) { next.textContent = 'Submit'; next.setAttribute('data-automation-id', 'pageFooterSubmitButton'); }
}
document.getElementById('next').onclick = () => {
  if (at === STEPS.length - 1) { fetch('/submit', {method: 'POST'}); return; }
  const missing = [...document.querySelectorAll('#step input[aria-required=true]')].filter((i) =>
    i.type === 'radio' ? !document.querySelector(`input[name="${i.name}"]:checked`) : !i.value);
  document.querySelector('[data-automation-id=errorBanner]')?.remove();
  if (missing.length) {
    document.getElementById('step').insertAdjacentHTML('afterbegin', '<div data-automation-id="errorBanner" role="alert">Errors found</div>');
    return;
  }
  at++; setTimeout(show, 400);
};
show();
</script></body></html>""" % json.dumps(STEPS)


class _Site(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        data = PAGE.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        SUBMITS.append(self.path)
        self.send_response(204)
        self.end_headers()

    def log_message(self, *a):
        pass


class WorkdayAutoNextE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls.tmp.name)
        settings = Settings(data_dir=tmp / "data")
        settings.ensure_dirs()
        (settings.profile_dir / "standing_answers.json").write_text(
            json.dumps({"work_authorization_us": "Yes", "sponsorship_us": "No", "us_answers_for_us_roles": True}), encoding="utf-8")
        pdf = settings.output_dir / "current_resume.pdf"
        pdf.write_bytes(b"%PDF-1.4\n% e2e test resume\n")
        cls.api_port, cls.site_port = free_port(), free_port()
        app = create_app(settings, StubClient("Fine."), PROFILE, TOKEN, pdf)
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
        manifest["content_scripts"][0]["matches"].append("http://*.myworkdayjobs.com/*")
        (ext / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        apply_environment(load_settings())
        cls.pw = sync_playwright().start()
        cls.ctx = cls.pw.chromium.launch_persistent_context(
            str(tmp / "chrome"), channel="chromium", headless=True,
            args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}", f"--host-resolver-rules=MAP {HOST} 127.0.0.1"])
        sw = start_or_clean_up(cls, cls.ctx, cls.pw, lambda: (setattr(cls.api, "should_exit", True), cls.site.shutdown(), cls.tmp.cleanup()))
        sw.evaluate("cfg => chrome.storage.local.set(cfg)", {"backendUrl": f"http://127.0.0.1:{cls.api_port}", "token": TOKEN,
                                                             "autoNext": True, "autoFill": True, "autoSubmit": False})

    @classmethod
    def tearDownClass(cls):
        cls.ctx.close()
        cls.pw.stop()
        cls.api.should_exit = True
        cls.site.shutdown()
        cls.tmp.cleanup()

    def test_steps_through_to_review(self):
        SUBMITS.clear()
        page = self.ctx.new_page()
        page.goto(f"http://{HOST}:{self.site_port}/en-US/careers/job/Chicago---550-Van-Buren/Analyst_JR-0001/apply/applyManually")
        page.wait_for_selector("#tailor-panel-host", state="attached", timeout=15000)
        page.evaluate("() => document.querySelector('#tailor-panel-host').shadowRoot.getElementById('fill').click()")
        page.wait_for_function("() => /Review/.test(document.getElementById('active').textContent)", timeout=120000)
        page.wait_for_timeout(5000)  # time in which a wrong press of Submit would show
        status = page.evaluate("() => document.querySelector('#tailor-panel-host').shadowRoot.getElementById('status').textContent")
        page.close()
        self.assertEqual(SUBMITS, [])
        self.assertRegex(status, r"(?i)review|submit yourself")


if __name__ == "__main__":
    unittest.main()
