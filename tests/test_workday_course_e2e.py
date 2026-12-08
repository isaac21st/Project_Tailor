"""A whole Workday application, step by step, on its own (2026-12-08, the person: "work on pushing project tailor to work
on other workday first"). One made-up company, every step a real Workday application has: My Information (the "How Did
You Hear About Us?" search box, the previous-worker radios, the phone type list), My Experience (resume), Application
Questions 1 of 2 and 2 of 2 (Yes/No list buttons), Voluntary Disclosures (lists plus the terms box, which is the
person's to tick), Self Identify (name, date, disability boxes) and Review.

Three company setups seen on Workday sites:
  classic  footer "Save and Continue" (pageFooterNextButton), an error banner when something is missing
  newer    footer "Next" (bottom-navigation-next-button), errors only under the fields
  slow     3 s of a blank loading page between steps, the footer taken away and drawn again as a new button

Each must reach Review by itself (the test ticks only the terms box, as the person would), never press Submit, and
send the right answers on every step."""
from __future__ import annotations

import http.server
import json
import shutil
import sys
import tempfile
import threading
import time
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

TOKEN = "wd-course-token"
HOST = "acme.wd5.myworkdayjobs.com"
STANDING = {"disability": "Yes", "veteran": "I am not a protected veteran", "sponsorship_us": "No", "gender": "Female",
            "work_authorization_us": "Yes", "us_citizen": "Yes", "us_answers_for_us_roles": True, "over_18": "Yes",
            "guess_unanswered": "No"}
LOG: dict[str, list] = {}
PERSON = PROFILE.model_copy(update={"phone_type": "Mobile", "how_heard": "LinkedIn"})

PAGE = r"""<!doctype html><html><head><title>Apply - Workday</title></head><body>
<div data-automation-id="applyFlowPage">
<div data-automation-id="jobPostingHeader">Associate Product Manager</div>
<div data-automation-id="progressBar"><div data-automation-id="progressBarActiveStep" id="active"></div></div>
<div id="step"></div></div>
<div id="footer"></div>
<script>
const VARIANT = location.pathname.split("/")[1];
window.__pressed = [];
const req = (s) => s + '<abbr title="required">*</abbr>';
const text = (id, label, r = true) => `<div data-automation-id="formField-${id}"><label for="${id}">${r ? req(label) : label}</label>` +
  `<input id="${id}" data-automation-id="${id}" ${r ? 'aria-required="true" data-req="text"' : ""}></div>`;
const lb = (id, label, r = true, value = "Select One") => `<div data-automation-id="formField-${id}"><label for="${id}">${r ? req(label) : label}</label>` +
  `<button type="button" id="${id}" aria-haspopup="listbox" ${r ? 'aria-required="true" data-req="lb"' : ""}>${value}</button></div>`;
const radios = (id, q) => `<fieldset data-automation-id="formField-${id}" data-req="radio" data-name="${id}"><legend>${req(q)}</legend>` +
  `<div><input type="radio" id="${id}-y" name="${id}" value="true"><label for="${id}-y">Yes</label></div>` +
  `<div><input type="radio" id="${id}-n" name="${id}" value="false"><label for="${id}-n">No</label></div></fieldset>`;
const prompt = (id, label) => `<div data-automation-id="formField-${id}" data-req="prompt"><label for="${id}">${req(label)}</label>` +
  `<input id="${id}" data-uxi-widget-type="selectinput" data-uxi-multiselect-id="ms-${id}" placeholder="Search"></div>`;
const LISTS = {
  country: ["United States of America", "Canada"], phoneType: ["Home", "Mobile", "Work"],
  workAuth: ["Yes", "No"], sponsor: ["Yes", "No"], adult: ["Yes", "No"], relatives: ["Yes", "No"], nonCompete: ["Yes", "No"],
  gender: ["Female", "Male", "I do not wish to self-identify"],
  ethnicity: ["Hispanic or Latino", "Asian (Not Hispanic or Latino)", "White (Not Hispanic or Latino)", "I do not wish to self-identify"],
  veteran: ["I am not a protected veteran", "I identify as one or more of the classifications of protected veteran", "I do not wish to self-identify"],
};
const SOURCES = ["LinkedIn", "Indeed", "Company Website", "Employee Referral"];
const STEPS = [
  ["My Information", () => prompt("source", "How Did You Hear About Us?") +
    radios("candidateIsPreviousWorker", "Have you previously worked for Acme?") +
    lb("country", "Country", true, "United States of America") +
    text("legalNameSection_firstName", "First Name") + text("legalNameSection_lastName", "Last Name") +
    text("addressSection_city", "City", false) + text("email", "Email Address") +
    lb("phoneType", "Phone Device Type") + text("phone-number", "Phone Number")],
  ["My Experience", () => `<h3>Resume/CV</h3><div data-automation-id="formField-resume"><label for="resume">Upload a file (5MB max)</label>` +
    `<input type="file" id="resume" data-automation-id="file-upload-input-ref"></div>` + text("linkedinQuestion", "LinkedIn", false)],
  ["Application Questions 1 of 2", () => lb("workAuth", "Are you legally authorized to work in the United States?") +
    lb("sponsor", "Will you now or in the future require sponsorship for employment visa status (e.g., H-1B visa status)?") +
    lb("adult", "Are you at least 18 years of age?")],
  ["Application Questions 2 of 2", () => lb("relatives", "Do you have any relatives currently employed by Acme?") +
    lb("nonCompete", "Are you bound by a non-compete or non-solicitation agreement?")],
  ["Voluntary Disclosures", () => lb("gender", "Gender") + lb("ethnicity", "Ethnicity", false) + lb("veteran", "Veteran Status") +
    `<div data-automation-id="formField-agreementCheckbox" data-req="check"><input type="checkbox" id="terms" aria-required="true">` +
    `<label for="terms">${req("Yes, I have read and consent to the terms and conditions")}</label></div>`],
  ["Self Identify", () => `<h3>Voluntary Self-Identification of Disability</h3>` + text("sid-name", "Name") +
    `<fieldset data-automation-id="formField-dateSignedOn" data-req="date"><legend>${req("Date")}</legend>` +
    `<input id="dt-dateSectionMonth-input" role="spinbutton" data-automation-id="dateSectionMonth-input" aria-label="Month">` +
    `<input id="dt-dateSectionDay-input" role="spinbutton" data-automation-id="dateSectionDay-input" aria-label="Day">` +
    `<input id="dt-dateSectionYear-input" role="spinbutton" data-automation-id="dateSectionYear-input" aria-label="Year"></fieldset>` +
    `<div data-automation-id="formField-disabilityStatus" role="group" aria-labelledby="dlab" data-req="check"><span id="dlab">${req("Please check one of the boxes below:")}</span>` +
    `<div><input type="checkbox" id="d1"><label for="d1">Yes, I have a disability, or have had one in the past</label></div>` +
    `<div><input type="checkbox" id="d2"><label for="d2">No, I do not have a disability and have not had one in the past</label></div>` +
    `<div><input type="checkbox" id="d3"><label for="d3">I do not want to answer</label></div></div>`],
  ["Review", () => `<h2>Review</h2><p>Check your application, then submit it.</p>`],
];
let at = 0;
function footer() {
  const last = at === STEPS.length - 1;
  const f = document.getElementById("footer");
  const id = VARIANT === "newer" ? "bottom-navigation-next-button" : "pageFooterNextButton";
  const label = last ? "Submit" : VARIANT === "newer" ? "Next" : "Save and Continue";
  f.innerHTML = `<div data-automation-id="pageFooter"><button type="button" data-automation-id="pageFooterBackButton" id="back">Back</button>` +
    `<button type="button" data-automation-id="${last ? "pageFooterSubmitButton" : id}" id="next">${label}</button></div>`;
  document.getElementById("next").onclick = next;
}
function show() {
  document.getElementById("active").textContent = `current step ${at + 1} of ${STEPS.length} ${STEPS[at][0]}`;
  document.getElementById("step").innerHTML = `<h2>${STEPS[at][0]}</h2>` + STEPS[at][1]();
  footer();
}
function missing() {
  const out = [];
  for (const el of document.querySelectorAll("#step [data-req]")) {
    const k = el.dataset.req;
    const ok = k === "text" ? !!el.value :
      k === "lb" ? el.textContent.trim() !== "Select One" :
      k === "radio" ? !!el.querySelector("input:checked") :
      k === "prompt" ? !!el.querySelector("[data-uxi-widget-type=selectinputlistitem]") :
      k === "check" ? !!el.querySelector("input:checked") :
      k === "date" ? [...el.querySelectorAll("input")].every((i) => i.value) : true;
    if (!ok) out.push(el);
  }
  return out;
}
function values() {
  const v = {};
  for (const el of document.querySelectorAll("#step input, #step button[aria-haspopup]")) {
    if (el.getAttribute("aria-haspopup")) v[el.id] = el.textContent.trim();
    else if (el.type === "radio" || el.type === "checkbox") { if (el.checked) v[el.name || el.id] = el.id; }
    else if (el.type === "file") v[el.id] = el.files.length ? el.files[0].name : "";
    else if (el.getAttribute("data-uxi-widget-type") === "selectinput")
      v[el.id] = [...el.parentElement.querySelectorAll("[data-uxi-widget-type=selectinputlistitem]")].map((t) => t.textContent).join("|");
    else v[el.id] = el.value;
  }
  return v;
}
function next() {
  window.__pressed.push(at === STEPS.length - 1 ? "SUBMIT" : "next:" + STEPS[at][0]);
  if (at === STEPS.length - 1) { fetch("/submit", { method: "POST" }); return; }
  document.querySelectorAll("[data-automation-id=errorBanner], [data-automation-id=errorMessage]").forEach((e) => e.remove());
  const bad = missing();
  if (bad.length) {
    if (VARIANT !== "newer")
      document.getElementById("step").insertAdjacentHTML("afterbegin", `<div data-automation-id="errorBanner" role="alert">Errors Found ${bad.length}</div>`);
    for (const el of bad) el.closest("[data-automation-id^=formField]").insertAdjacentHTML("beforeend", '<p data-automation-id="errorMessage" role="alert">Error: The field is required and must have a value.</p>');
    return;
  }
  fetch("/log", { method: "POST", body: JSON.stringify({ variant: VARIANT, step: STEPS[at][0], values: values() }) });
  at++;
  if (VARIANT === "slow") {
    document.getElementById("step").innerHTML = '<div data-automation-id="loadingSpinner">Loading</div>';
    document.getElementById("footer").innerHTML = "";
    setTimeout(show, 3000);
  } else setTimeout(show, 600);
}
// list buttons: a press opens the list, an option pressed becomes the answer
document.addEventListener("click", (e) => {
  const b = e.target.closest("button"); if (!b || !LISTS[b.id]) return;
  window.__pressed.push(b.id);
  document.querySelectorAll("[role=listbox].lb").forEach((l) => l.remove());
  const ul = document.createElement("ul"); ul.setAttribute("role", "listbox"); ul.className = "lb"; ul.id = b.id + "-list";
  b.setAttribute("aria-controls", ul.id);
  for (const o of LISTS[b.id]) {
    const li = document.createElement("li"); li.setAttribute("role", "option"); li.textContent = o;
    li.addEventListener("click", () => { b.textContent = o; ul.remove(); });
    ul.appendChild(li);
  }
  document.body.appendChild(ul);
});
// "How Did You Hear About Us?": Enter searches, a result pressed becomes a tag under the box
document.addEventListener("keydown", (e) => {
  const input = e.target; if (e.key !== "Enter" || input.getAttribute("data-uxi-widget-type") !== "selectinput") return;
  document.querySelectorAll(".results").forEach((l) => l.remove());
  const q = input.value.toLowerCase(), found = SOURCES.filter((x) => x.toLowerCase().includes(q));
  const box = document.createElement("div"); box.className = "results"; box.setAttribute("role", "listbox");
  for (const item of found) {
    const o = document.createElement("div"); o.setAttribute("role", "option"); o.setAttribute("data-automation-id", "menuItem");
    o.innerHTML = `<div data-automation-id="promptLeafNode">${item}</div>`;
    o.addEventListener("click", () => {
      const tag = document.createElement("div"); tag.setAttribute("data-uxi-widget-type", "selectinputlistitem");
      tag.setAttribute("data-uxi-multiselect-id", "ms-" + input.id); tag.textContent = item;
      input.parentElement.appendChild(tag); input.value = ""; box.remove();
    });
    box.appendChild(o);
  }
  input.parentElement.appendChild(box);
});
// Workday's date parts take typing only: a value set by script is thrown back out
document.addEventListener("input", (e) => {
  const el = e.target; if (el.getAttribute("role") !== "spinbutton") return;
  if (e.inputType === "insertText") el.dataset.kept = el.value; else el.value = el.dataset.kept || "";
}, true);
show();
</script></body></html>"""


class _Site(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        data = PAGE.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path == "/log":
            entry = json.loads(body)
            LOG.setdefault(entry["variant"], []).append(entry)
        else:
            LOG.setdefault("SUBMIT", []).append(self.path)
        self.send_response(204)
        self.end_headers()

    def log_message(self, *a):
        pass


class WorkdayCourseE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls.tmp.name)
        settings = Settings(data_dir=tmp / "data")
        settings.ensure_dirs()
        (settings.profile_dir / "standing_answers.json").write_text(json.dumps(STANDING), encoding="utf-8")
        pdf = settings.output_dir / "current_resume.pdf"
        pdf.write_bytes(b"%PDF-1.4\n% e2e test resume\n")
        cls.api_port, cls.site_port = free_port(), free_port()
        app = create_app(settings, StubClient("Fine."), PERSON, TOKEN, pdf)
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
                                                             "autoFill": True, "autoSubmit": False})

    @classmethod
    def tearDownClass(cls):
        cls.ctx.close()
        cls.pw.stop()
        cls.api.should_exit = True
        cls.site.shutdown()
        cls.tmp.cleanup()

    def run_course(self, variant: str):
        LOG.pop(variant, None)
        LOG.pop("SUBMIT", None)
        page = self.ctx.new_page()
        page.goto(f"http://{HOST}:{self.site_port}/{variant}/en-US/careers/job/Chicago/Associate-PM_JR-0001/apply/applyManually")
        page.wait_for_selector("#tailor-panel-host", state="attached", timeout=15000)
        active = lambda: page.evaluate("() => document.getElementById('active').textContent")  # noqa: E731
        status = lambda: page.evaluate(  # noqa: E731
            "() => document.querySelector('#tailor-panel-host').shadowRoot.getElementById('status').textContent")
        if "My Information" in active() and not page.evaluate("() => !!document.querySelector('[data-uxi-widget-type=selectinputlistitem]')"):
            time.sleep(3)  # auto-fill may already be running
        if not LOG.get(variant):
            page.evaluate("() => document.querySelector('#tailor-panel-host').shadowRoot.getElementById('fill').click()")
        ticked = answered = False
        deadline = time.time() + 300
        seen = []
        while time.time() < deadline:
            now = active()
            if not seen or seen[-1] != now:
                seen.append(now)
            if "Review" in now:
                break
            # the non-compete question is the person's (a legal statement, never guessed): they pick it once Tailor
            # has answered the other question of that step
            if "2 of 2" in now and not answered and page.evaluate(
                    "() => (document.getElementById('relatives') || {}).textContent === 'No'"):
                time.sleep(1)
                page.click("#nonCompete")
                page.click("#nonCompete-list li:has-text('No')")
                answered = True
            # the terms box is the person's: tick it once Tailor has filled the lists on that step
            if "Voluntary Disclosures" in now and not ticked and page.evaluate(
                    "() => (document.getElementById('veteran') || {}).textContent !== 'Select One'"):
                time.sleep(1)
                page.check("#terms")
                ticked = True
            time.sleep(0.5)
        time.sleep(5)  # time in which a wrong press of Submit would show
        pressed = page.evaluate("() => window.__pressed")
        final_status = status()
        left = page.evaluate("() => [JSON.stringify(values()), missing().map((e) => e.getAttribute('data-automation-id')).join(',')]")
        page.close()
        steps = {e["step"]: e["values"] for e in LOG.get(variant, [])}
        report = f"\n{variant}: steps seen {seen}\npressed {pressed}\nstatus {final_status!r}\nvalues {json.dumps(steps, indent=1)}\nlast page {left}"
        self.assertIn("Review", seen[-1], report)
        self.assertNotIn("SUBMIT", pressed, report)
        self.assertFalse(LOG.get("SUBMIT"), report)
        info, qs1, qs2 = steps["My Information"], steps["Application Questions 1 of 2"], steps["Application Questions 2 of 2"]
        self.assertEqual(info["legalNameSection_firstName"], "Jane", report)
        self.assertEqual(info["email"], "jane@example.com", report)
        self.assertEqual(info["source"], "LinkedIn", report)
        self.assertEqual(info["candidateIsPreviousWorker"], "candidateIsPreviousWorker-n", report)
        self.assertEqual(steps["My Experience"]["resume"].lower()[-4:], ".pdf", report)
        self.assertEqual((qs1["workAuth"], qs1["sponsor"], qs1["adult"]), ("Yes", "No", "Yes"), report)
        self.assertEqual((qs2["relatives"], qs2["nonCompete"]), ("No", "No"), report)
        vd, sid = steps["Voluntary Disclosures"], steps["Self Identify"]
        self.assertEqual((vd["gender"], vd["veteran"]), ("Female", "I am not a protected veteran"), report)
        self.assertEqual(sid.get("d1"), "d1", report)
        self.assertNotIn("d2", sid, report)
        return report

    def test_classic(self):
        print(self.run_course("classic"))

    def test_newer(self):
        print(self.run_course("newer"))

    def test_slow(self):
        print(self.run_course("slow"))


if __name__ == "__main__":
    unittest.main()
