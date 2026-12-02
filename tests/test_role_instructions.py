"""Role types the person makes on the Desk, with detailed resume and cover-letter instructions (2026-12-02): the API,
the instructions read into choices from the person's own resume only, and those choices reaching the resume."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from tailor.config import Settings  # noqa: E402
from tailor.fill.profile import Profile  # noqa: E402
from tailor.llm import StubClient  # noqa: E402
from tailor.resume import instructions  # noqa: E402
from tailor.server import plans  # noqa: E402
from tailor.server.app import create_app  # noqa: E402

TOKEN = "roles-token"
H = {"X-Tailor-Token": TOKEN}
PROFILE = Profile(first_name="Jane", last_name="Doe", email="jane@example.com", phone="(555) 010-0000")
PROJECTS = ["Clinic Scheduling Study", "Campus Food App Research", "Robotics Club Website"]
SKILLS = ["Data & Tools", "Design", "Languages"]


class FakeModel:
    """Answers like the model would, including a name not on the resume (which must be dropped)."""
    def __init__(self, answer):
        self.answer, self.calls = answer, 0

    def complete(self, prompt, **kw):
        self.calls += 1
        assert "MY TAILORING INSTRUCTIONS" in prompt and "Clinic Scheduling Study" in prompt
        return "Sure:\n" + json.dumps(self.answer)


class InstructionReading(unittest.TestCase):
    def test_model_choices_are_limited_to_the_resume(self):
        m = FakeModel({"lead": ["campus food app research", "Google Search Redesign"], "skip": ["Robotics Club Website"],
                       "skills_first": ["Design"], "emphasize": ["ux_research", "astrology"], "headline": "off",
                       "unmet": ["add a bullet about Figma"]})
        with tempfile.TemporaryDirectory() as d:
            import tailor.resume.instructions as ins
            orig = ins.choices_of
            ins.choices_of = lambda r: (PROJECTS, SKILLS)
            try:
                p = instructions.plan_for("Lead with the food app research...", None, m, Path(d))
                again = instructions.plan_for("Lead with the food app research...", None, m, Path(d))
            finally:
                ins.choices_of = orig
        self.assertEqual(p.lead, ["Campus Food App Research"])  # the invented project is gone
        self.assertEqual(p.skip, ["Robotics Club Website"])
        self.assertEqual((p.skills_first, p.emphasize, p.headline), (["Design"], ["ux_research"], "off"))
        self.assertEqual(p.unmet, ["add a bullet about Figma"])
        self.assertEqual((again.lead, m.calls), (p.lead, 1))  # read once, then kept

    def test_rules_without_a_model(self):
        text = ("Lead with the clinic scheduling study.\nDon't include the robotics club website.\n"
                "Put the Design skills line first.\nWeigh data analysis more. No headline.")
        p = instructions.by_rules(text, PROJECTS, SKILLS)
        self.assertEqual(p.lead, ["Clinic Scheduling Study"])
        self.assertEqual(p.skip, ["Robotics Club Website"])
        self.assertEqual(p.skills_first, ["Design"])
        self.assertIn("data", p.emphasize)
        self.assertEqual(p.headline, "off")

    def test_named_by_distinct_words(self):
        p = instructions.by_rules("Tell the food app story. Don't mention the robotics club.", PROJECTS, SKILLS)
        self.assertEqual((p.lead, p.skip), (["Campus Food App Research"], ["Robotics Club Website"]))
        self.assertEqual(instructions.by_rules("Lead with my research study.", PROJECTS, SKILLS).lead, [])  # generic words name nothing

    def test_cover_letter_tells_the_story_the_instructions_name(self):
        from tailor.fill.cover import pick_stories
        from tailor.fill.profile import Experience

        prof = PROFILE.model_copy(update={"experience": [
            Experience(employer="Northwind Rentals", title="Sales Associate", bullets=["Helped product customers with data"]),
            Experience(employer="Campus Food App Research", title="Designer", bullets=["Interviewed 20 students"]),
            Experience(employer="City Transit Study", title="Data Lead", bullets=["Built a product data model with SQL"])]})
        job = "Product Manager. Use data and SQL to build product. " * 5
        self.assertNotEqual(pick_stories(prof, job, "Product Manager")[0].employer, "Campus Food App Research")
        got = [x.employer for x in pick_stories(prof, job, "Product Manager",
                                                instruction="- Tell the food app story\n- Leave the rentals job out")]
        self.assertEqual(got, ["Campus Food App Research", "City Transit Study"])

    def test_instructions_keep_their_lines(self):
        self.assertEqual(plans.clean_goal("  - lead   with A\r\n- skip B\n\n\n\n- end  "), "- lead with A\n- skip B\n\n- end")


class RoleTypesApi(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = Settings(data_dir=Path(self.tmp.name))
        self.settings.ensure_dirs()
        self.c = TestClient(create_app(self.settings, StubClient(), PROFILE, TOKEN), base_url="http://127.0.0.1:8765")

    def tearDown(self):
        self.tmp.cleanup()

    def test_make_edit_use_and_delete_a_role_type(self):
        long_rules = "- Lead with the clinic study\n- Put Data & Tools first\n" + "- more detail\n" * 150
        r = self.c.post("/api/desk/tracks", headers=H, json={
            "name": "Product manager", "keywords": ["Product Manager", "APM"], "lead_with": ["Clinic Scheduling Study"],
            "emphasize": ["product", "data"], "resume_goal": long_rules, "cover_goal": "Open with why this product."})
        self.assertEqual(r.status_code, 200, r.text)
        t = r.json()
        self.assertEqual((t["id"], t["custom"], t["keywords"]), ("product_manager", True, ["product manager", "apm"]))
        self.assertIn("\n- Put Data & Tools first", t["resume_goal"])  # a detailed list keeps its lines
        self.assertEqual(self.c.post("/api/desk/tracks", headers=H, json={"name": "x", "emphasize": ["astrology"]}).status_code, 422)
        # a posting with that title reads as that role type, and gets its instructions
        pid = self.c.post("/api/desk/postings", headers=H, json={"source": "text", "url": "https://jobs.example.com/1", "text":
            ("Associate Product Manager\nAcme, Chicago, IL\nOwn the roadmap with engineering, run user research and define "
             "metrics. Work with data to prioritize features used by millions. ") * 4}).json()["id"]
        p = self.c.get(f"/api/desk/postings/{pid}", headers=H).json()
        self.assertEqual(p["role_type"]["id"], "product_manager")
        self.assertEqual((p["goals"]["resume_from"], p["goals"]["cover"]), ("role type", "Open with why this product."))
        t = self.c.patch("/api/desk/tracks/product_manager", headers=H, json={"name": "Product management"}).json()
        self.assertEqual((t["name"], t["lead_with"]), ("Product management", ["Clinic Scheduling Study"]))  # the rest kept
        self.c.patch(f"/api/desk/postings/{pid}", headers=H, json={"track": "product_manager"})
        self.assertEqual(self.c.delete("/api/desk/tracks/product_manager", headers=H).status_code, 200)
        self.assertEqual(self.c.get(f"/api/desk/postings/{pid}", headers=H).json()["track"], "")
        self.assertEqual(self.c.get("/api/desk/tracks", headers=H).json(), [])

    def test_a_profile_role_type_is_not_deleted_here(self):
        (self.settings.profile_dir / "career_profile.json").write_text(json.dumps({"tracks": [{"id": "ops", "name": "Ops"}]}))
        self.assertEqual(self.c.delete("/api/desk/tracks/ops", headers=H).status_code, 409)
        self.assertEqual(self.c.patch("/api/desk/tracks/ops", headers=H, json={"resume_goal": "lead with ops"}).status_code, 200)
        self.assertEqual(self.c.get("/api/desk/tracks", headers=H).json()[0]["resume_goal"], "lead with ops")


if __name__ == "__main__":
    unittest.main()
