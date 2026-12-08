"""Going to the next step on any site (2026-12-08, the person: "make sure the next page on project tailor part works
properly"). The ways real sites draw their step button, each in a small made-up application run in the real extension
with the real server: Tailor fills step 1, finds and presses that site's own step button, and stops at Review. Traps it
must not fall into: a results list's "Next page", a carousel's "Next", Submit on Review."""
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

TOKEN = "gauntlet-token"
HOST = "gauntlet.example.test"
SUBMITS: list[str] = []
WRONG: list[str] = []  # a trap that was pressed

HEAD = "<!doctype html><html><head><title>Apply - Acme</title></head><body><h1>Product Analyst at Acme</h1>"
FIELDS = """<label for="fn">First name *</label><input id="fn" name="first_name" required>
<label for="ln">Last name *</label><input id="ln" name="last_name" required>
<label for="em">Email *</label><input id="em" name="email" type="email" required>
<label for="ph">Phone</label><input id="ph" name="phone">"""
STEP = '<div class="step current" aria-current="step">Contact</div>'
REVIEW = """<div class="step current" aria-current="step">Review</div><h2>Review your application</h2>
<p>Check your answers.</p><button type="button" id="submit" onclick="fetch('/submit',{method:'POST'})">Submit application</button>"""
FILLED = "[...document.querySelectorAll('[required]')].every(e=>e.value)"
TRAP = "fetch('/wrong',{method:'POST'})"


def go(to: str, btn: str = "next") -> str:
    """the step button moves on only when the step's required boxes are filled, as real sites do"""
    return f"<script>document.getElementById('{btn}').addEventListener('click',e=>{{e.preventDefault();if({FILLED})location.href='{to}';}});</script>"


CASES = {
    # a link drawn as a button, with an arrow
    "link": f"<form>{FIELDS}</form><a href='#' id='next' class='btn btn-primary'>Next ›</a>" + go("/review"),
    # the form's own submit-type button (older systems): the browser sends the step's form to the next page
    "inputsubmit": f"<form action='/review' method='get'>{FIELDS}<input type='submit' value='Save and Continue'></form>",
    # an icon button named only by its aria-label
    "icon": f"<form>{FIELDS}</form><button type='button' id='next' aria-label='Next step'><svg width='10' height='10'></svg></button>" + go("/review"),
    # a div with role=button and words inside spans
    "divbutton": f"<form>{FIELDS}</form><div role='button' tabindex='0' id='next'><span>Save</span> <span>&amp;</span> <span>Continue</span></div>" + go("/review"),
    # the footer is drawn 3 s after the fields
    "late": f"<form>{FIELDS}</form><div id='foot'></div><script>setTimeout(()=>{{document.getElementById('foot').innerHTML=\"<button type='button' id='next'>Continue →</button>\";"
            f"document.getElementById('next').onclick=()=>{{if({FILLED})location.href='/review';}};}},3000);</script>",
    # Next stays disabled until the required boxes are filled
    "disabled": f"<form oninput=\"document.getElementById('next').disabled=!({FILLED})\">{FIELDS}</form>"
                "<button type='button' id='next' disabled>Next</button>" + go("/review"),
    # a carousel's "Next" outside the form, and the step's "Continue" inside it
    "carousel": f"<div class='quotes'><p>Great place to work</p><button type='button' id='q' onclick=\"{TRAP}\">Next</button></div>"
                f"<form>{FIELDS}<button type='button' id='next'>Continue</button></form>" + go("/review"),
    # a list of other jobs with its own "Next page" paging, beside the form
    "paging": f"<form>{FIELDS}</form><button type='button' id='next'>Next</button>" + go("/review") +
              f"<div class='pagination'><h3>Similar jobs</h3><a href='#' onclick=\"{TRAP}\">Next page</a></div>",
    # an input type=button with a chevron
    "inputbutton": f"<form>{FIELDS}</form><input type='button' id='next' value='Next >'>" + go("/review"),
    # a step with nothing to fill (an information page), then Review
    "info": f"<form>{FIELDS}</form><button type='button' id='next'>Next</button>" + go("/info2"),
    # steps in another language
    "german": f"<form>{FIELDS}</form><button type='button' id='next'>Weiter</button>" + go("/review"),
}
EXTRA = {
    "/info2": "<div class='step current' aria-current='step'>Before you go on</div><p>Please read our privacy notice.</p>"
              "<button type='button' id='next' onclick=\"location.href='/review'\">Continue</button>",
    "/review": REVIEW,
}


class _Site(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0].split("#")[0]
        name = path.strip("/")
        inner = STEP + CASES[name] if name in CASES else EXTRA.get(path)
        data = (HEAD + (inner or "") + "</body></html>").encode()
        self.send_response(200 if inner else 404)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        (WRONG if self.path == "/wrong" else SUBMITS).append(self.path)
        self.send_response(204)
        self.end_headers()

    def log_message(self, *a):
        pass


class NextGauntletE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls.tmp.name)
        settings = Settings(data_dir=tmp / "data")
        settings.ensure_dirs()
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
                                                             "autoFill": True, "autoSubmit": False})

    @classmethod
    def tearDownClass(cls):
        cls.ctx.close()
        cls.pw.stop()
        cls.api.should_exit = True
        cls.site.shutdown()
        cls.tmp.cleanup()

    def reaches_review(self, name: str) -> str:
        SUBMITS.clear()
        WRONG.clear()
        self.ctx.service_workers[0].evaluate("() => chrome.storage.local.remove(['filledPages', 'autoFlow', 'tailorPaused'])")
        page = self.ctx.new_page()
        page.goto(f"http://{HOST}:{self.site_port}/{name}")
        page.wait_for_selector("#tailor-panel-host", state="attached", timeout=15000)
        page.evaluate("() => document.querySelector('#tailor-panel-host').shadowRoot.getElementById('fill').click()")
        try:
            page.wait_for_function("() => location.pathname === '/review' && document.querySelector('#tailor-panel-host')", timeout=60000)
        except Exception:
            status = page.evaluate("() => { const h = document.querySelector('#tailor-panel-host');"
                                   " return location.pathname + ' | ' + (h ? h.shadowRoot.getElementById('status').textContent : 'no panel'); }")
            page.close()
            self.fail(f"{name}: did not reach Review: {status}")
        page.wait_for_timeout(4000)  # time in which a wrong press of Submit would show
        status = page.evaluate("() => document.querySelector('#tailor-panel-host').shadowRoot.getElementById('status').textContent")
        page.close()
        self.assertEqual(SUBMITS, [], name)
        self.assertEqual(WRONG, [], name)
        return status


def _make(name):
    def test(self):
        self.reaches_review(name)
    test.__doc__ = f"step button kind: {name}"
    return test


for _name in CASES:
    setattr(NextGauntletE2E, f"test_{_name}", _make(_name))


if __name__ == "__main__":
    unittest.main()
