"""Next pages the way Claude goes through them (2026-12-27, the person: "make tailor work more like claude ... hitting
the next pages for me"). Single-page applications whose address never changes, each a case the old loop stopped on:
steps that reuse the same box names, a forward button with no usual name (the local model picks it from the page's
buttons), and a site that takes 15 s to draw its next step. Every step must be filled, Review reached, Submit never
pressed, and each step written to the trip log."""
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
from tailor.server.app import create_app  # noqa: E402

TOKEN = "claude-like-token"
HOST = "spa.example.test"
SUBMITS: list[str] = []


class PickFirst:
    """The local model, as far as these pages need it: the forward button is the first one it is shown."""
    def __init__(self):
        self.prompts: list[str] = []

    def complete(self, prompt, **kw):
        self.prompts.append(prompt)
        return '{"index": 0}'


def spa(steps: list[str], button: str = "Next", extra_buttons: str = "", delay_ms: int = 0) -> str:
    """One page; each step's boxes are swapped in by script. The step's button moves on only when its required boxes
    are filled, as real sites do. The last step is Review with Submit."""
    js_steps = json.dumps(steps)
    return f"""<!doctype html><html><head><title>Apply - Acme</title></head><body><h1>Product Analyst at Acme</h1>
<form id="f" onsubmit="return false"><div id="app"></div>
<div id="foot">{extra_buttons}<button type="button" id="next">{button}</button></div></form>
<script>
const steps = {js_steps};
let i = 0;
function draw() {{
  const app = document.getElementById('app');
  if (i >= steps.length) {{
    document.getElementById('foot').remove();
    app.innerHTML = "<h2>Review your application</h2><p>Check your answers.</p>" +
      "<button type='button' id='submit' onclick=\\"fetch('/submit',{{method:'POST'}})\\">Submit application</button>";
    return;
  }}
  app.innerHTML = steps[i];
}}
document.getElementById('next').addEventListener('click', () => {{
  if (![...document.querySelectorAll('#app [required]')].every(e => e.value)) return;
  window.__filled = (window.__filled || []).concat([...document.querySelectorAll('#app input')].map(e => e.value));
  i++;
  document.getElementById('app').innerHTML = '';
  setTimeout(draw, {delay_ms});
}});
draw();
</script></body></html>"""


ONE = "<label for='a'>{label} *</label><input id='a' name='answer' required>"
CONTACT = ("<label for='fn'>First name *</label><input id='fn' name='first_name' required>"
           "<label for='ln'>Last name *</label><input id='ln' name='last_name' required>"
           "<label for='em'>Email *</label><input id='em' name='email' type='email' required>")
CASES = {
    # after the contact step, three steps that are each one box named "answer" in the same place: only the label changes
    "samekeys": spa([CONTACT, ONE.format(label="First name"), ONE.format(label="Last name"), ONE.format(label="Email")]),
    # the forward button has no usual name; beside it, Back and Save draft (never pressed)
    "oddbutton": spa([CONTACT, "<label for='ph'>Phone *</label><input id='ph' name='phone' required>"],
                     button="Onward", extra_buttons="<button type='button' onclick=\"fetch('/wrong',{method:'POST'})\">Back</button>"
                                                    "<button type='button' onclick=\"fetch('/wrong',{method:'POST'})\">Save draft</button>"),
    # the next step takes 15 s to draw (the old loop gave up after 12)
    "slow": spa([CONTACT, "<label for='ph'>Phone *</label><input id='ph' name='phone' required>"], delay_ms=15000),
}
C = ["Jane", "Doe", "jane@example.com"]
WANT = {"samekeys": C + C, "oddbutton": C + ["PHONE"], "slow": C + ["PHONE"]}


class _Site(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        name = self.path.split("?")[0].strip("/")
        data = CASES.get(name, "").encode()
        self.send_response(200 if data else 404)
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


class ClaudeLikeNextE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls.tmp.name)
        cls.settings = settings = Settings(data_dir=tmp / "data")
        settings.ensure_dirs()
        pdf = settings.output_dir / "current_resume.pdf"
        pdf.write_bytes(b"%PDF-1.4\n% e2e test resume\n")
        cls.api_port, cls.site_port = free_port(), free_port()
        cls.model = PickFirst()
        app = create_app(settings, cls.model, PROFILE, TOKEN, pdf)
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

    def trips(self):
        p = self.settings.data_dir / "trips.jsonl"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def through(self, name: str):
        SUBMITS.clear()
        self.ctx.service_workers[0].evaluate("() => chrome.storage.local.remove(['filledPages', 'autoFlow', 'tailorPaused'])")
        page = self.ctx.new_page()
        page.goto(f"http://{HOST}:{self.site_port}/{name}")
        page.wait_for_selector("#tailor-panel-host", state="attached", timeout=15000)
        page.evaluate("() => document.querySelector('#tailor-panel-host').shadowRoot.getElementById('fill').click()")
        try:
            page.wait_for_function("() => !!document.getElementById('submit')", timeout=120000)
        except Exception:
            status = page.evaluate("() => { const h = document.querySelector('#tailor-panel-host');"
                                   " return (h ? h.shadowRoot.getElementById('status').textContent : 'no panel'); }")
            page.close()
            self.fail(f"{name}: did not reach Review: {status}")
        page.wait_for_timeout(4000)  # time in which a wrong press of Submit would show
        filled = page.evaluate("() => window.__filled || []")
        page.close()
        want = [PROFILE.phone if w == "PHONE" else w for w in WANT[name]]
        self.assertEqual(filled, want, name)
        self.assertEqual(SUBMITS, [], name)

    def test_steps_that_reuse_the_same_box_names(self):
        self.through("samekeys")

    def test_a_forward_button_with_no_usual_name_is_picked_from_the_page(self):
        self.through("oddbutton")
        self.assertTrue(any("1. " not in p and "0. Onward" in p for p in self.model.prompts), self.model.prompts)
        self.assertTrue(all("Back" not in p and "draft" not in p for p in self.model.prompts))  # never offered
        self.assertTrue(any(t["event"] == "picked_button" and t["detail"] == "Onward" for t in self.trips()))

    def test_a_slow_next_step_is_waited_for(self):
        self.through("slow")
        events = [t["event"] for t in self.trips() if t["host"] == HOST]
        self.assertIn("moved", events)
        self.assertIn("filled", events)


if __name__ == "__main__":
    unittest.main()
