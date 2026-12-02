"""(base harness copied from test_inline_entries_e2e) Education and work entries added through an editor drawn in the page (2026-11-23, Workable / Bask Health: "+ Add"
opens School, Field of study, Degree and MM/YYYY dates in place, with Update and Cancel; no dialog). The real extension
and server on a copy of that markup: every school and job is added and saved with the editor's own Update, and the
application is never submitted."""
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

TOKEN = "adobe-like-token"
HOST = "careers.adobe-copy.test"
SUBMITS: list[str] = []

EDU = [("school", "School", True), ("field_of_study", "Field of study", False), ("degree", "Degree", False),
       ("start_date", "Start date", False), ("end_date", "End date", False)]
WORK = [("title", "Title", True), ("company", "Company", False), ("industry", "Industry", False),
        ("summary", "Summary", False), ("start_date", "Start date", True), ("end_date", "End date", False)]

PAGE = """<!doctype html><html><head><title>Associate Product Manager - Acme - Application</title></head><body>
<form data-ui="application-form" onsubmit="event.preventDefault(); fetch('/submit', {method: 'POST'});">
<section data-ui="section"><h3>Personal information</h3>
  <label for="firstname">First name *</label><input id="firstname" name="firstname">
  <label for="lastname">Last name *</label><input id="lastname" name="lastname">
  <label for="email">Email *</label><input id="email" name="email" type="email">
  <label for="phone">Phone</label><input id="phone" name="phone"></section>
<section data-ui="section"><div>Profile</div><div data-ui="section-fields">
  <div data-ui="education"><div><p>Education (Optional)</p><button type="button" data-ui="add-section" aria-label="Add Education">+ Add</button></div>
    <div class="saved"></div><div class="editor"></div></div>
  <div data-ui="experience"><div><p>Experience (Optional)</p><button type="button" data-ui="add-section" aria-label="Add Experience">+ Add</button></div>
    <div class="saved"></div><div class="editor"></div></div>
  <div><label for="resume">Resume *</label><input id="resume" type="file" name="resume"></div>
</div></section>
<button type="submit" data-ui="apply-button">Submit application</button>
</form>
<script>
const FIELDS = %s;
for (const kind of ["education", "experience"]) {
  const box = document.querySelector(`[data-ui=${kind}]`);
  box.querySelector("[data-ui=add-section]").onclick = () => {
    const ed = box.querySelector(".editor");
    if (ed.children.length) return;
    for (const [name, label, req] of FIELDS[kind]) {
      const id = kind + "_" + name;
      ed.insertAdjacentHTML("beforeend", `<div><label id="${id}_label" for="${id}">${req ? "* " : ""}${label}${req ? "" : " (Optional)"}</label>
        <input type="text" id="${id}" name="${name}" aria-labelledby="${id}_label" ${name.endsWith("date") ? 'placeholder="MM/YYYY"' : ""}></div>`);
    }
    // like Workable's masked dates: a value set by script (an input event that is not typing) is dropped
    for (const d of ed.querySelectorAll("input[placeholder='MM/YYYY']"))
      d.addEventListener("input", (e) => {
        if (e.inputType !== "insertText") { d.value = ""; return; }
        const n = d.value.replace(/\D/g, "").slice(0, 6);  // the mask adds the slash itself
        d.value = n.length > 2 ? n.slice(0, 2) + "/" + n.slice(2) : n;
      });
    if (kind === "experience") ed.insertAdjacentHTML("beforeend", '<label><input type="checkbox" name="current"> I currently work here</label>');
    ed.insertAdjacentHTML("beforeend", '<button type="button" data-ui="save-section">Update</button><button type="button" data-ui="cancel-section">Cancel</button>');
    ed.querySelector("[data-ui=save-section]").onclick = () => {
      const v = Object.fromEntries([...ed.querySelectorAll("input[type=text]")].map((i) => [i.name, i.value]));
      if (!v[FIELDS[kind][0][0]]) return;  // its required box: the editor stays open
      v.current = (ed.querySelector("input[name=current]") || {}).checked || false;
      const row = document.createElement("div");
      row.className = "entry";
      row.dataset.entry = JSON.stringify(v);
      row.textContent = (v.school || v.title) + (v.company ? ", " + v.company : "");
      box.querySelector(".saved").append(row);
      ed.innerHTML = "";
    };
    ed.querySelector("[data-ui=cancel-section]").onclick = () => { ed.innerHTML = ""; };
  };
}
</script></body></html>""" % json.dumps({"education": EDU, "experience": WORK})



ADOBE = """<!doctype html><html><head><title>Apply - Adobe-like</title></head><body>
<form><h2>My Experience</h2><div class="section-title">Work experience:</div>
%s
<button type="button">+ Add experience</button></form></body></html>""" % "".join(
    f'''<div class="entry"><div><label for="t{i}">Job title*</label><input id="t{i}" value="{t}"></div>
    <div><label for="c{i}">Company*</label><input id="c{i}" value="{c}"></div>
    <div><label for="f{i}">From*</label><input id="f{i}" placeholder="MM/YYYY"></div>
    <div><label for="d{i}">Role description</label><textarea id="d{i}"></textarea></div></div>'''
    for i, (t, c) in enumerate([("Research Associate", "UNIVERSITY OF MICHIGAN, SCHOOL OF INFORMATION"),
                                ("Senior Sales Associate", "ACME RENTAL GROUP")]))


class _Site(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        data = ADOBE.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass

class AdobeLikeEntriesE2E(unittest.TestCase):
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
                                                             "autoNext": False, "autoSubmit": False})

    @classmethod
    def tearDownClass(cls):
        cls.ctx.close()
        cls.pw.stop()
        cls.api.should_exit = True
        cls.site.shutdown()
        cls.tmp.cleanup()

    def test_prefilled_jobs_with_a_role_description_are_matched(self):
        # Adobe, 2026-11-24: the site filled the jobs from the resume (company names in capitals); each entry has a Role
        # description box. Every job was flagged "not a job on your resume" and every Job title "unrecognized".
        page = self.ctx.new_page()
        page.goto(f"http://{HOST}:{self.site_port}/apply")
        page.wait_for_selector("#tailor-panel-host", state="attached", timeout=15000)
        page.evaluate("() => document.querySelector('#tailor-panel-host').shadowRoot.getElementById('fill').click()")
        page.wait_for_function("() => document.getElementById('d0').value && document.getElementById('d1').value", timeout=60000)
        box = page.evaluate("() => document.querySelector('#tailor-panel-host').shadowRoot.querySelector('.box').innerText")
        desc = page.evaluate("() => [document.getElementById('d0').value, document.getElementById('d1').value]")
        page.close()
        self.assertNotIn("not a job on your resume", box)
        self.assertNotIn("Job title (unrecognized", box)
        self.assertIn("interviews", desc[0])  # Research Associate's own bullet (the test profile's)


if __name__ == "__main__":
    unittest.main()
