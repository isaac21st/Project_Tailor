"""A plan for each job on the Desk (2026-12-01): role type, resume / cover-letter goals, dates and a timeline, through the
API; and the plan steering tailoring (the chosen role type and goal reach the tailoring engine)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from tailor.config import Settings  # noqa: E402
from tailor.fill.profile import Profile  # noqa: E402
from tailor.llm import StubClient  # noqa: E402
from tailor.server import plans  # noqa: E402
from tailor.server.app import create_app  # noqa: E402

TOKEN = "plans-token"
H = {"X-Tailor-Token": TOKEN}
PROFILE = Profile(first_name="Jane", last_name="Doe", email="jane@example.com", phone="(555) 010-0000")
CAREER = {"tracks": [
    {"id": "product", "name": "Product, UX and design", "role_terms": ["product manager", "associate product manager"],
     "industry_terms": ["product management", "roadmap"], "emphasize": ["product"], "evidence": ["ACME"]},
    {"id": "healthcare", "name": "Healthcare consulting", "role_terms": ["healthcare consultant"],
     "industry_terms": ["health system", "healthcare"], "emphasize": ["healthcare"], "evidence": ["CLINIC"]},
]}
PM = """Associate Product Manager
Acme Robotics, Mountain View, CA
Responsibilities: own the product roadmap with engineering and design, run user research, define product management
metrics and launch features used by millions of people. Work with data to prioritize. """ * 3
CONSULT = """Healthcare Consultant
Northwind Advisory, Chicago, IL
Help health system clients improve operations, throughput and care access. Healthcare consulting projects with hospital
leaders, data analysis and presentations to executives. """ * 3


class JobPlans(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = Settings(data_dir=Path(self.tmp.name))
        self.settings.ensure_dirs()
        (self.settings.profile_dir / "career_profile.json").write_text(json.dumps(CAREER), encoding="utf-8")
        self.c = TestClient(create_app(self.settings, StubClient(), PROFILE, TOKEN), base_url="http://127.0.0.1:8765")

    def tearDown(self):
        self.tmp.cleanup()

    def add(self, text, url):
        return self.c.post("/api/desk/postings", json={"text": text, "url": url, "source": "text"}, headers=H).json()["id"]

    def patch(self, pid, **body):
        return self.c.patch(f"/api/desk/postings/{pid}", json=body, headers=H)

    def test_role_type_is_found_then_chosen(self):
        pid = self.add(PM, "https://jobs.example.com/acme/1")
        p = self.c.get(f"/api/desk/postings/{pid}", headers=H).json()
        self.assertEqual(p["role_type"], {"id": "product", "name": "Product, UX and design", "auto": True})
        p = self.patch(pid, track="healthcare").json()
        self.assertEqual(p["role_type"]["id"], "healthcare")
        self.assertFalse(p["role_type"]["auto"])
        self.assertEqual(self.patch(pid, track="astronaut").status_code, 422)  # only the person's own role types
        self.assertEqual(self.patch(pid, track="").json()["role_type"]["id"], "product")  # back to the posting's

    def test_filter_by_role_type_and_stage(self):
        a, b = self.add(PM, "https://jobs.example.com/acme/1"), self.add(CONSULT, "https://jobs.example.com/nw/2")
        self.patch(b, stage="applying")
        ids = lambda **q: [p["id"] for p in self.c.get("/api/desk/postings", params=q, headers=H).json()]  # noqa: E731
        self.assertEqual(ids(track="product"), [a])
        self.assertEqual(ids(track="healthcare"), [b])
        self.assertEqual(ids(stage="applying"), [b])
        tracks = {t["id"]: t for t in self.c.get("/api/desk/tracks", headers=H).json()}
        self.assertEqual(tracks["healthcare"]["jobs"], 1)
        self.assertEqual(tracks["healthcare"]["by_stage"]["applying"], 1)

    def test_goals_job_first_then_role_type(self):
        pid = self.add(PM, "https://jobs.example.com/acme/1")
        r = self.c.put("/api/desk/tracks/product/goals", json={"resume_goal": "lead with product work", "cover_goal": "why this product"}, headers=H)
        self.assertEqual(r.status_code, 200)
        g = self.c.get(f"/api/desk/postings/{pid}", headers=H).json()["goals"]
        self.assertEqual((g["resume"], g["resume_from"], g["cover_from"]), ("lead with product work", "role type", "role type"))
        g = self.patch(pid, resume_goal="  lead with   the robotics project ").json()["goals"]
        self.assertEqual((g["resume"], g["resume_from"]), ("lead with the robotics project", "job"))
        self.assertEqual(g["cover"], "why this product")  # the cover goal still comes from the role type
        self.assertEqual(self.c.put("/api/desk/tracks/nope/goals", json={}, headers=H).status_code, 404)

    def test_dates_timeline_and_upcoming(self):
        pid = self.add(PM, "https://jobs.example.com/acme/1")
        soon = (date.today() + timedelta(days=3)).isoformat()
        self.assertEqual(self.patch(pid, deadline="next week").status_code, 422)
        p = self.patch(pid, deadline=soon).json()
        self.assertEqual(p["deadline"], soon)
        self.assertIn("due in 3 days", [f["text"] for f in p["flags"]])
        up = self.c.get("/api/desk/upcoming", headers=H).json()
        self.assertEqual([(e["kind"], e["date"]) for e in up], [("deadline", soon)])
        p = self.patch(pid, stage="applied").json()  # applied: a follow-up two weeks on, the deadline no longer counts
        self.assertEqual(p["dates"]["follow_up"], (date.today() + timedelta(days=14)).isoformat())
        self.assertNotIn("deadline", [e["kind"] for e in self.c.get("/api/desk/upcoming", headers=H).json()])
        iv = (date.today() + timedelta(days=2)).isoformat()
        p = self.patch(pid, interviews=[{"date": iv, "time": "10:00", "note": "recruiter screen"}], outcome="interview").json()
        self.assertIn("interview in 2 days", [f["text"] for f in p["flags"]])
        kinds = [e["kind"] for e in self.c.get("/api/desk/upcoming", params={"days": 30}, headers=H).json()]
        self.assertEqual(kinds, ["interview"])  # an answer came: no follow-up reminder
        whats = [e["what"] for e in p["events"]]
        for w in ("saved", "applied", "outcome: interview", "interview added"):
            self.assertIn(w, whats)

    def test_overdue_follow_up(self):
        p = {"id": "x", "stage": "applied", "outcome": "", "dates": {"follow_up": (date.today() - timedelta(days=1)).isoformat()}}
        self.assertEqual(plans.plan_flags(p), [{"level": "amber", "text": "follow-up overdue"}])
        self.assertTrue(plans.upcoming([p])[0]["overdue"])
        plans.on_applied(p, datetime(2026, 1, 1))  # a date the person set is kept
        self.assertEqual(p["dates"]["follow_up"], (date.today() - timedelta(days=1)).isoformat())

    def test_plan_reaches_the_tailoring_engine(self):
        from unittest import mock

        from tailor.resume.auto import TailorReport, TailorResult

        seen = {}

        def fake_tailor(base, text, **kw):
            seen.update(kw)
            return TailorResult(None, TailorReport(applied=False, job_id="x", reason="test"))

        from tailor.resume.schema import Resume

        c = TestClient(create_app(self.settings, StubClient(), PROFILE, TOKEN, base_resume=Resume.model_construct()),
                       base_url="http://127.0.0.1:8765")
        pid = c.post("/api/desk/postings", json={"text": PM, "url": "https://jobs.example.com/acme/1", "source": "text"},
                     headers=H).json()["id"]
        c.patch(f"/api/desk/postings/{pid}", json={"track": "healthcare", "resume_goal": "lead with clinic work"}, headers=H)
        with mock.patch("tailor.server.app.tailor_resume", fake_tailor):
            c.post(f"/api/desk/postings/{pid}/tailor", json={}, headers=H)
            self.assertEqual((seen["instruction"], seen["track_id"]), ("lead with clinic work", "healthcare"))
            # the extension's own call, on the job's page: the same plan, found by the job link
            seen.clear()
            c.post("/api/tailor", json={"url": "https://jobs.example.com/acme/1", "title": "APM", "page_text": PM}, headers=H)
            self.assertEqual((seen["instruction"], seen["track_id"]), ("lead with clinic work", "healthcare"))
            # an instruction typed now wins over the goal
            seen.clear()
            c.post(f"/api/desk/postings/{pid}/tailor", json={"instruction": "lead with data"}, headers=H)
            self.assertEqual(seen["instruction"], "lead with data")


if __name__ == "__main__":
    unittest.main()
