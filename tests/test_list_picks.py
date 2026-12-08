"""Fields of study a site lists in its own words, and the person's own picks kept for the next site (2026-12-03)."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from tailor.config import Settings  # noqa: E402
from tailor.fill import list_picks  # noqa: E402
from tailor.fill.forms import FieldOption  # noqa: E402
from tailor.fill.profile import Profile  # noqa: E402
from tailor.llm import StubClient  # noqa: E402
from tailor.server.app import create_app  # noqa: E402

TOKEN = "picks-token"
H = {"X-Tailor-Token": TOKEN}


def opts(*labels):
    return [FieldOption(value=x, label=x) for x in labels]


class CloseOptionTests(unittest.TestCase):
    def test_broader_option(self):
        o = list_picks.close_option("Business Administration", opts("Business", "Business Analytics", "Biology"))
        self.assertEqual(o.label, "Business")

    def test_fuller_option_wins_over_broader(self):
        o = list_picks.close_option("Business Administration",
                                    opts("Business", "Business Administration and Management", "Public Administration"))
        self.assertEqual(o.label, "Business Administration and Management")

    def test_option_that_contains_the_answer(self):
        self.assertEqual(list_picks.close_option("History", opts("History and Archaeology", "Art")).label,
                         "History and Archaeology")

    def test_one_shared_word_is_not_enough(self):
        self.assertIsNone(list_picks.close_option("Information Technology",
                                                  opts("Information Security", "Medical Technology", "Informatics Systems")))


class ChooseEndpointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = Settings(data_dir=Path(self.tmp.name))
        self.settings.profile_dir.mkdir(parents=True, exist_ok=True)
        self.c = TestClient(create_app(self.settings, StubClient(), Profile(first_name="Jane", last_name="Doe", email="jane@example.com", phone="(555) 010-0000"), TOKEN),
                            base_url="http://127.0.0.1:8765")

    def tearDown(self):
        self.tmp.cleanup()

    def choose(self, value, options):
        r = self.c.post("/api/choose", headers=H, json={"value": value, "key": "edu_field", "options": options})
        return r.json()["choice"]

    def test_close_match_for_field_of_study(self):
        self.assertEqual(self.choose("Business Administration", ["Biology", "Business"]), "Business")

    def test_the_persons_pick_is_remembered_for_the_next_site(self):
        self.assertIsNone(self.choose("Information Technology", ["Informatics Systems", "Information Security"]))
        r = self.c.post("/api/choose/learn", headers=H,
                        json={"value": "Information Technology", "key": "edu_field", "label": "Informatics Systems"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.choose("Information Technology", ["Information Security", "Informatics Systems"]),
                         "Informatics Systems")
        # a site without that option: still nothing, never a guess
        self.assertIsNone(self.choose("Information Technology", ["Information Security"]))

    def test_learning_needs_the_token(self):
        r = self.c.post("/api/choose/learn", json={"value": "x", "key": "edu_field", "label": "y"})
        self.assertIn(r.status_code, (401, 403))


if __name__ == "__main__":
    unittest.main()
