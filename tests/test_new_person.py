"""A second person sets Project Tailor up from their own resume (2026-11-22: a friend's first install filled forms with the
example person's address and could not use her own dates on Workday). Nothing here uses the owner's data."""
from __future__ import annotations

import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from tailor.fill.profile import parse_dates, profile_from_resume  # noqa: E402
from tailor.profile.import_resume import import_resume  # noqa: E402

RESUME = Path(__file__).resolve().parent / "fixtures" / "second_person.txt"


def make_profile(data: Path) -> None:
    """scripts/new_profile.py --resume, into a data folder of its own."""
    import new_profile

    cfg = data.parent / "config.toml"
    cfg.write_text(f'data_dir = "{data.as_posix()}"\n', encoding="utf-8")
    with mock.patch.dict(os.environ, {"TAILOR_CONFIG": str(cfg)}), mock.patch.object(sys, "argv", ["new_profile.py", "--resume", str(RESUME)]):
        assert new_profile.main() == 0


class NewPersonSetupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "data"
        make_profile(self.data)
        self.prof = self.data / "profile"

    def tearDown(self):
        self.tmp.cleanup()

    def test_her_preferences_start_empty_never_the_example_persons(self):
        extras = json.loads((self.prof / "profile_overrides.json").read_text(encoding="utf-8"))["extras"]
        self.assertEqual(extras.get("address"), "")
        self.assertEqual(extras.get("gpa"), "")
        self.assertEqual(extras.get("location_preferences"), [])
        standing = json.loads((self.prof / "standing_answers.json").read_text(encoding="utf-8"))
        self.assertEqual(standing["relocation_ok_cities"], [])
        self.assertIsNone(standing["in_person_max_percent"])
        self.assertFalse((self.prof / "career_profile.json").exists())  # the example's targets are not hers
        self.assertTrue((self.prof / "examples" / "career_profile.json").exists())  # kept to read

    def test_her_own_resume_is_the_base(self):
        base = json.loads((self.prof / "base_resume.json").read_text(encoding="utf-8"))
        self.assertEqual(base["header"]["name"], "Priya Shah")

    def test_the_server_reads_her_files(self):
        from tailor.resume.schema import Resume

        resume = Resume.model_validate_json((self.prof / "base_resume.json").read_text(encoding="utf-8"))
        over = json.loads((self.prof / "profile_overrides.json").read_text(encoding="utf-8"))
        p = profile_from_resume(resume, overrides=over.get("name_overrides"), extras=over.get("extras"),
                                education_starts=over.get("education_starts"), education_order=over.get("education_order"),
                                fields_of_study=over.get("fields_of_study"))
        self.assertEqual([x.employer for x in p.experience], ["Lone Star Clinic", "City Health Department", "Austin Food Bank"])
        self.assertTrue(p.experience[0].current)
        self.assertEqual((p.experience[0].start.year, p.experience[0].start.month), (2024, 6))
        self.assertEqual((p.experience[2].start.month, p.experience[2].end.month), (1, 5))
        self.assertIsNone(p.experience[1].end.month)  # "Summer 2023": no month is made up
        self.assertEqual((p.experience[1].start.year, p.experience[1].start.month), (2023, None))  # but it began in 2023
        self.assertEqual((p.education[0].degree, p.education[0].field, p.education[0].end.year), ("Bachelor of Science", "Public Health", 2024))
        self.assertFalse(p.city)  # not "Riverton": My info is hers to fill
        self.assertIsNone(p.phone_type)  # blank is no answer: never a dropdown's first option (2026-12-08)


class DateTests(unittest.TestCase):
    def test_the_ways_other_resumes_write_dates(self):
        ym = lambda y: (y.year, y.month) if y else None  # noqa: E731
        cases = {"06/2022 – 05/2024": ((2022, 6), (2022 + 2, 5), False), "2020 - 2022": ((2020, None), (2022, None), False),
                 "June 2023 to August 2023": ((2023, 6), (2023, 8), False), "05/2024 - present": ((2024, 5), None, True),
                 "Jun. 2022 – Current": ((2022, 6), None, True), "6/23 - 8/23": ((2023, 6), (2023, 8), False),
                 "May 2026 - Present": ((2026, 5), None, True), "February 1 – 6, 2026": ((2026, 2), (2026, 2), False)}
        for text, (start, end, current) in cases.items():
            s, e, c, _ = parse_dates(text)
            self.assertEqual((ym(s), ym(e), c), (start, end, current), text)
        self.assertEqual(parse_dates("Anticipated Graduation: May 2027")[1:], (parse_dates("Expected May 2027")[1], False, True))


class TailoringFindsHerWorkSection(unittest.TestCase):
    def test_a_work_section_by_another_name_is_her_work(self):
        from tailor.resume.auto import _pro

        resume = import_resume(RESUME).resume
        resume.sections[1].heading = "WORK HISTORY"
        self.assertEqual(_pro(resume).entries[0].title, "Lone Star Clinic")


class NewPersonWorkdayE2E(unittest.TestCase):
    """Her own jobs in Workday's "My Experience" entries, with her own dates, through the real extension."""

    @classmethod
    def setUpClass(cls):
        import uvicorn
        from ext_helpers import start_or_clean_up
        from playwright.sync_api import sync_playwright
        from test_workday_experience_e2e import EXT, HOST, _Site, free_port

        from tailor.config import Settings, apply_environment, load_settings
        from tailor.llm import StubClient
        from tailor.server.app import create_app

        cls.tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls.tmp.name)
        data = tmp / "data"
        make_profile(data)
        resume = import_resume(RESUME).resume
        settings = Settings(data_dir=data)
        settings.ensure_dirs()
        pdf = settings.output_dir / "current_resume.pdf"
        pdf.write_bytes(b"%PDF-1.4\n% e2e test resume\n")
        cls.api_port, cls.site_port = free_port(), free_port()
        app = create_app(settings, StubClient("Fine."), profile_from_resume(resume), "new-person-token", pdf, base_resume=resume)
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
        sw.evaluate("cfg => chrome.storage.local.set(cfg)", {"backendUrl": f"http://127.0.0.1:{cls.api_port}", "token": "new-person-token"})
        cls.host = HOST

    @classmethod
    def tearDownClass(cls):
        cls.ctx.close()
        cls.pw.stop()
        cls.api.should_exit = True
        cls.site.shutdown()
        cls.tmp.cleanup()

    def test_her_jobs_and_dates(self):
        page = self.ctx.new_page()
        page.goto(f"http://{self.host}:{self.site_port}/en-US/careers/job/apply")
        page.wait_for_selector("#tailor-panel-host", state="attached", timeout=10000)
        page.evaluate("() => { const r = document.querySelector('#tailor-panel-host').shadowRoot; r.getElementById('fill').click(); }")
        page.wait_for_function("() => [...document.querySelectorAll('[id$=--jobTitle]')].length === 3 && "
                               "[...document.querySelectorAll('[id$=--jobTitle]')].every(e => e.value)", timeout=40000)
        page.wait_for_timeout(2500)
        work = page.evaluate("""() => [...document.querySelectorAll('[id$=--jobTitle]')].map(t => {
            const n = t.id.split('--')[0], el = (s) => document.getElementById(n + '--' + s) || document.getElementById(n + '--' + s + '-input'), v = (s) => (el(s) || {}).value;
            return [t.value, v('companyName'), v('startDate-dateSectionMonth'), v('startDate-dateSectionYear'),
                    v('endDate-dateSectionMonth'), v('endDate-dateSectionYear'), (el('currentlyWorkHere') || {}).checked,
                    v('roleDescription') || '']; })""")
        self.assertEqual([w[:7] for w in work], [
            ["Operations Analyst", "Lone Star Clinic", "06", "2024", "", "", True],
            ["Data Intern", "City Health Department", "", "2023", "", "2023", False],  # "Summer 2023": the year, no made-up month
            ["Volunteer Coordinator Intern", "Austin Food Bank", "01", "2023", "05", "2023", False],
        ])
        self.assertIn("patient intake", work[0][7])  # her own bullets in the role description
        page.close()


if __name__ == "__main__":
    unittest.main()
