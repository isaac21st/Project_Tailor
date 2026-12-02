"""Going on to the next step by itself (2026-11-22, the person: "the goal was for project tailor to push past the next page
button"). A made-up three-step application, in the real extension with the real server: Tailor fills step 1, presses
Next, fills step 2, presses Continue, and stops at the Review page. Submit is never pressed. Two kinds of site: steps that
load as new pages, and steps swapped in place by the page's own script."""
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

TOKEN = "auto-next-token"
HOST = "steps.example.test"
SUBMITS: list[str] = []

HEAD = "<!doctype html><html><head><title>Apply - Acme</title></head><body><h1>Product Analyst at Acme</h1>"
STEP1 = """<div class="step current" aria-current="step">Contact</div><form>
<label for="fn">First name *</label><input id="fn" name="first_name" required>
<label for="ln">Last name *</label><input id="ln" name="last_name" required>
<label for="em">Email *</label><input id="em" name="email" type="email" required>
<label for="ph">Phone</label><input id="ph" name="phone"></form>
<button type="button" id="next">Next</button>"""
STEP2 = """<div class="step current" aria-current="step">Questions</div><form>
<label for="li">LinkedIn profile</label><input id="li" name="linkedin">
<label for="auth">Are you authorized to work in the United States? *</label>
<select id="auth" name="auth" required><option value="">Select</option><option>Yes</option><option>No</option></select></form>
<button type="button" id="next">Continue</button>"""
STEP3 = """<div class="step current" aria-current="step">Review</div><h2>Review your application</h2>
<p>Check your answers.</p><button type="button" id="submit" onclick="fetch('/submit',{method:'POST'})">Submit application</button>"""

# steps that load as new pages: Next goes to the next address only when the step's required boxes are filled
PAGES = {
    "/apply/1": STEP1.replace(">Next<", ">Save &amp; Next<") + """<script>document.getElementById('next').onclick=()=>{
      if([...document.querySelectorAll('[required]')].every(e=>e.value)) location.href='/apply/2';};</script>""",
    "/apply/2": STEP2 + """<script>document.getElementById('next').onclick=()=>{
      if([...document.querySelectorAll('[required]')].every(e=>e.value)) location.href='/apply/3';};</script>""",
    "/apply/3": STEP3,
    # a required check-all-that-apply question only the person answers: Tailor waits until ANY box is ticked (not only
    # the first one, 2026-12-01), then goes on by itself
    "/group/1": """<div class="step current" aria-current="step">Questions</div><form><fieldset>
<legend>Which teams interest you? Please select all that apply. *</legend>
<label><input type="checkbox" name="teams" value="a" required> Payments</label>
<label><input type="checkbox" name="teams" value="b"> Growth</label>
<label><input type="checkbox" name="teams" value="c"> Platform</label></fieldset></form>
<button type="button" id="next">Next</button><script>document.getElementById('next').onclick=()=>{
      if([...document.querySelectorAll('input[name=teams]')].some(e=>e.checked)) location.href='/apply/3';};</script>""",
}
# one page whose script swaps each step in (React-style)
SPA = """<div id="app"></div><script>
const steps = %s; let at = 0;
function show() { document.getElementById('app').innerHTML = steps[at];
  const b = document.getElementById('next');
  if (b) b.onclick = () => { if ([...document.querySelectorAll('[required]')].every(e => e.value)) { at++; setTimeout(show, 300); } }; }
show();</script>""" % json.dumps([STEP1, STEP2, STEP3])


class _Site(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0].split("#")[0]
        body = HEAD + (SPA if path == "/spa" else PAGES.get(path, "")) + "</body></html>"
        data = body.encode()
        self.send_response(200 if path == "/spa" or path in PAGES else 404)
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


class AutoNextE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls.tmp.name)
        settings = Settings(data_dir=tmp / "data")
        settings.ensure_dirs()
        (settings.profile_dir / "standing_answers.json").write_text(json.dumps({"work_authorization_us": "Yes"}), encoding="utf-8")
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
        manifest["content_scripts"][0]["matches"].append(f"http://{HOST}/*")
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

    def run_flow(self, start: str, at_review):
        SUBMITS.clear()
        # pages an earlier test filled are not filled again on their own: each flow starts fresh
        self.ctx.service_workers[0].evaluate("() => chrome.storage.local.remove(['filledPages', 'autoFlow', 'tailorPaused'])")
        page = self.ctx.new_page()
        page.goto(f"http://{HOST}:{self.site_port}{start}")
        page.wait_for_selector("#tailor-panel-host", state="attached", timeout=15000)
        page.evaluate("() => document.querySelector('#tailor-panel-host').shadowRoot.getElementById('fill').click()")
        page.wait_for_function(at_review, timeout=90000)
        page.wait_for_timeout(4000)  # time in which a wrong press of Submit would show
        status = page.evaluate("() => document.querySelector('#tailor-panel-host').shadowRoot.getElementById('status').textContent")
        page.close()
        return status

    def test_steps_that_load_as_new_pages(self):
        status = self.run_flow("/apply/1", "() => location.pathname === '/apply/3' && document.querySelector('#tailor-panel-host')")
        self.assertEqual(SUBMITS, [])  # never submitted
        self.assertRegex(status, r"(?i)review|submit yourself")

    def test_steps_swapped_in_by_the_page(self):
        status = self.run_flow("/spa", "() => !!document.getElementById('submit')")
        self.assertEqual(SUBMITS, [])
        self.assertRegex(status, r"(?i)review|submit yourself")

    def test_waits_for_any_box_of_a_check_all_question(self):
        SUBMITS.clear()
        page = self.ctx.new_page()
        page.goto(f"http://{HOST}:{self.site_port}/group/1")
        page.wait_for_selector("#tailor-panel-host", state="attached", timeout=15000)
        page.evaluate("() => document.querySelector('#tailor-panel-host').shadowRoot.getElementById('fill').click()")
        page.wait_for_function("() => /goes on to the next step once/.test(document.querySelector('#tailor-panel-host')"
                               ".shadowRoot.getElementById('status').textContent)", timeout=90000)
        page.wait_for_timeout(3000)
        self.assertEqual(page.evaluate("() => location.pathname"), "/group/1")  # waits for the person
        page.check("input[value=c]")  # the third box, not the first
        page.wait_for_function("() => location.pathname === '/apply/3' && document.querySelector('#tailor-panel-host')",
                               timeout=60000)
        page.wait_for_timeout(3000)
        self.assertEqual(SUBMITS, [])
        page.close()

    def panel_click(self, page, button_id):
        page.evaluate(f"() => document.querySelector('#tailor-panel-host').shadowRoot.getElementById('{button_id}').click()")

    def test_pause_holds_and_resume_carries_on(self):
        # 2026-12-01, the person: "the option when the person can hit pause or resume"
        SUBMITS.clear()
        page = self.ctx.new_page()
        page.goto(f"http://{HOST}:{self.site_port}/apply/1")
        page.wait_for_selector("#tailor-panel-host", state="attached", timeout=15000)
        page.wait_for_timeout(1500)
        self.panel_click(page, "pause")
        page.wait_for_timeout(500)
        self.panel_click(page, "fill")
        page.wait_for_timeout(8000)
        self.assertEqual(page.input_value("#fn"), "")  # paused: nothing filled
        self.assertEqual(page.evaluate("() => location.pathname"), "/apply/1")
        self.panel_click(page, "pause")  # Resume
        page.wait_for_function("() => location.pathname === '/apply/3' && document.querySelector('#tailor-panel-host')",
                               timeout=90000)
        page.wait_for_timeout(3000)
        self.assertEqual(SUBMITS, [])
        page.close()

    def test_an_item_switched_off_is_left_to_the_person(self):
        page = self.ctx.new_page()
        page.goto(f"http://{HOST}:{self.site_port}/apply/1")
        page.wait_for_selector("#tailor-panel-host", state="attached", timeout=15000)
        page.wait_for_timeout(1500)
        page.evaluate("""() => { const b = document.querySelector('#tailor-panel-host').shadowRoot
                                   .querySelector('input[data-item=info]'); b.click(); }""")
        self.assertEqual(self.ctx.service_workers[0].evaluate("() => chrome.storage.local.get('fillItems')"),
                         {"fillItems": {"info": False}})
        page.evaluate("() => document.getElementById('next').onclick = null")  # stay on this step
        self.panel_click(page, "fill")
        page.wait_for_function("() => /filled|need you|Needs you/i.test(document.querySelector('#tailor-panel-host')"
                               ".shadowRoot.getElementById('status').textContent)", timeout=60000)
        page.wait_for_timeout(2000)
        self.assertEqual(page.input_value("#fn"), "")  # the person fills their own info
        self.ctx.service_workers[0].evaluate("() => chrome.storage.local.remove('fillItems')")
        page.close()


if __name__ == "__main__":
    unittest.main()
