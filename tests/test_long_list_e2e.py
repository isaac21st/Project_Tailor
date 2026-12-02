"""Long lists that draw only the options on screen (2026-11-30, the person: "the scroll down items, it should be able to
scroll down until it finds the item that matches my info"). Two virtual lists, in the real extension with the real
server: a Workday-style list button (State, Michigan far down a list of 50) and a typed combobox whose list ignores typing
(Country, United States near the end of 200). Each draws about 7 options at a time; Tailor scrolls each list until the
answer shows, then picks it. Nothing is submitted."""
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

TOKEN = "long-list-token"
HOST = "longlist.example.test"
SUBMITS: list[str] = []

STATES = ["Alabama", "Alaska", "Arizona", "Arkansas", "California", "Colorado", "Connecticut", "Delaware", "Florida",
          "Georgia", "Hawaii", "Idaho", "Illinois", "Indiana", "Iowa", "Kansas", "Kentucky", "Louisiana", "Maine", "Maryland",
          "Massachusetts", "Michigan", "Minnesota", "Mississippi", "Missouri", "Montana", "Nebraska", "Nevada",
          "New Hampshire", "New Jersey", "New Mexico", "New York", "North Carolina", "North Dakota", "Ohio", "Oklahoma",
          "Oregon", "Pennsylvania", "Rhode Island", "South Carolina", "South Dakota", "Tennessee", "Texas", "Utah",
          "Vermont", "Virginia", "Washington", "West Virginia", "Wisconsin", "Wyoming"]
COUNTRIES = [f"Country {i:03d}" for i in range(190)] + ["United Kingdom", "United States", "Uruguay", "Uzbekistan",
                                                         "Vanuatu", "Vietnam", "Yemen", "Zambia", "Zimbabwe"]

PAGE = """<!doctype html><html><head><title>Apply - Acme</title><style>
.vlist { position: absolute; z-index: 5; background: #fff; border: 1px solid #999; width: 260px; height: 210px; overflow-y: auto; }
.vlist .opt { position: absolute; left: 0; right: 0; height: 30px; line-height: 30px; padding-left: 6px; }
.field { position: relative; margin: 14px 0; }
</style></head><body><h1>Product Analyst at Acme</h1>
<form onsubmit="event.preventDefault(); fetch('/submit', {method: 'POST'});">
<div class="field"><label for="fn">First name *</label><input id="fn" name="first_name"></div>
<div class="field"><label for="ln">Last name *</label><input id="ln" name="last_name"></div>
<div class="field"><label for="em">Email *</label><input id="em" name="email" type="email"></div>
<div class="field"><label id="state_label">State *</label>
  <button type="button" id="state" aria-haspopup="listbox" aria-labelledby="state_label state" aria-controls="state_list">Select One</button>
  <div class="vlist" role="listbox" id="state_list" hidden></div></div>
<div class="field"><label for="country">Country of residence *</label>
  <input id="country" role="combobox" aria-controls="country_list" aria-expanded="false" autocomplete="off">
  <div class="vlist" role="listbox" id="country_list" hidden></div></div>
<button type="submit">Submit application</button>
</form>
<script>
// a virtual list: only the options in view are in the page; the rest are drawn as it scrolls
function virtualList(list, items, onPick) {
  const inner = document.createElement("div");
  inner.style.height = (items.length * 30) + "px";
  inner.style.position = "relative";
  list.append(inner);
  const draw = () => {
    const first = Math.floor(list.scrollTop / 30), last = Math.min(items.length, first + 8);
    inner.innerHTML = "";
    for (let i = first; i < last; i++) {
      const o = document.createElement("div");
      o.className = "opt"; o.setAttribute("role", "option"); o.textContent = items[i]; o.style.top = (i * 30) + "px";
      o.onclick = () => { onPick(items[i]); list.hidden = true; };
      inner.append(o);
    }
  };
  list.addEventListener("scroll", draw);
  return () => { list.hidden = false; list.scrollTop = 0; draw(); };
}
const stateBtn = document.getElementById("state");
const openStates = virtualList(document.getElementById("state_list"), %s, (v) => { stateBtn.textContent = v; });
stateBtn.onclick = openStates;
const country = document.getElementById("country");
const openCountries = virtualList(document.getElementById("country_list"), %s,
  (v) => { country.value = v; country.dataset.picked = v; country.setAttribute("aria-expanded", "false"); });
// typing does not filter this list (like the Microsoft and Netflix location lists): it only opens it
country.addEventListener("input", () => { if (!document.getElementById("country_list").hidden) return;
  country.setAttribute("aria-expanded", "true"); openCountries(); });
country.addEventListener("focus", () => { country.setAttribute("aria-expanded", "true"); openCountries(); });
country.addEventListener("keydown", (e) => { if (e.key === "Escape") document.getElementById("country_list").hidden = true; });
</script></body></html>""" % (json.dumps(STATES), json.dumps(COUNTRIES))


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


class LongListE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls.tmp.name)
        settings = Settings(data_dir=tmp / "data")
        settings.ensure_dirs()
        pdf = settings.output_dir / "current_resume.pdf"
        pdf.write_bytes(b"%PDF-1.4\n% e2e test resume\n")
        cls.api_port, cls.site_port = free_port(), free_port()
        profile = PROFILE.model_copy(update={"state": "Michigan", "country": "United States", "city": "Ann Arbor"})
        app = create_app(settings, StubClient("Fine."), profile, TOKEN, pdf)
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
                                                             "autoNext": False, "autoSubmit": False})

    @classmethod
    def tearDownClass(cls):
        cls.ctx.close()
        cls.pw.stop()
        cls.api.should_exit = True
        cls.site.shutdown()
        cls.tmp.cleanup()

    def test_scrolls_each_long_list_to_the_answer(self):
        page = self.ctx.new_page()
        logs: list[str] = []
        page.on("console", lambda m: logs.append(m.text))
        page.goto(f"http://{HOST}:{self.site_port}/apply")
        page.wait_for_selector("#tailor-panel-host", state="attached", timeout=15000)
        page.evaluate("() => document.querySelector('#tailor-panel-host').shadowRoot.getElementById('fill').click()")
        try:
            page.wait_for_function("() => document.getElementById('state').textContent === 'Michigan' && "
                                   "document.getElementById('country').dataset.picked === 'United States'", timeout=90000)
        finally:
            state = page.evaluate("() => document.getElementById('state').textContent")
            country = page.evaluate("() => document.getElementById('country').dataset.picked || document.getElementById('country').value")
            status = page.evaluate("() => document.querySelector('#tailor-panel-host').shadowRoot.getElementById('status').textContent")
            page.close()
            print("state:", state, "| country:", country, "| status:", status, "\n", "\n".join(l for l in logs if "tailor" in l)[-2000:])
        self.assertEqual(state, "Michigan")
        self.assertEqual(country, "United States")
        self.assertEqual(SUBMITS, [])


if __name__ == "__main__":
    unittest.main()
