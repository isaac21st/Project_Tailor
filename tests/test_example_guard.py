"""The made-up example person never fills a real form (2026-12-08: a friend's install filled her forms wrongly)."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tailor.fill.example_guard import EXAMPLES, example_left, example_message  # noqa: E402
from tailor.fill.profile import profile_from_resume  # noqa: E402
from tailor.resume.schema import Resume  # noqa: E402


def example_profile(extras=None):
    resume = Resume.model_validate_json((EXAMPLES / "base_resume.json").read_text(encoding="utf-8"))
    return profile_from_resume(resume, extras=extras)


class ExampleGuardTests(unittest.TestCase):
    def test_the_example_person_is_caught(self):
        left = example_left(example_profile())
        self.assertIn("name", left)
        self.assertIn("email", left)
        self.assertIn("scripts/new_profile.py", example_message(left))

    def test_the_example_address_is_caught_on_a_real_person(self):
        extras = json.loads((EXAMPLES / "profile_overrides.json").read_text(encoding="utf-8"))["extras"]
        p = example_profile(extras).model_copy(update={"first_name": "Sam", "last_name": "Lee", "email": "sam@lee.test",
                                                       "phone": "(555) 123-9876"})
        self.assertEqual(sorted(example_left(p)), ["address", "postal_code"])
        self.assertIn("My info", example_message(example_left(p)))

    def test_a_real_person_passes(self):
        p = example_profile().model_copy(update={"first_name": "Sam", "last_name": "Lee", "email": "sam@lee.test",
                                                 "phone": "(555) 123-9876", "address": "9 Oak Ave", "postal_code": "90210"})
        self.assertEqual(example_left(p), [])


if __name__ == "__main__":
    unittest.main()
