"""Jobs kept off the one-page resume but entered on application forms (2026-11-30, the person: "my prev work experience
that i didnt include due to lack of spacing"; "consider all of them")."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tailor.fill.profile import profile_from_resume  # noqa: E402
from tailor.resume.schema import Resume  # noqa: E402

RESUME = {
    "header": {"name": "Jane Doe", "contact": [{"text": "jane@example.com", "url": "mailto:jane@example.com"}]},
    "sections": [{"heading": "EXPERIENCE", "entries": [
        {"title": "Acme", "location": "Chicago, IL", "roles": [{"title": "Analyst", "dates": "June 2025 - Present", "bullets": ["Did a thing"]}]},
        {"title": "Beta Co", "location": "Austin, TX", "roles": [{"title": "Associate", "dates": "June 2022 - May 2024", "bullets": []}]},
    ]}],
}
EXTRA = [
    {"employer": "Gamma Lab", "title": "UX Researcher", "location": "Remote", "dates": "January 2025 - March 2025",
     "bullets": ["Ran usability tests"]},
    {"employer": "Delta Care", "title": "Technician", "dates": "November 2021 - April 2022", "bullets": []},
    {"employer": "Acme", "title": "Analyst", "dates": "June 2025 - Present"},  # already on the resume: not twice
]


class FormOnlyJobsTests(unittest.TestCase):
    def test_added_in_date_order_and_not_twice(self):
        resume = Resume.model_validate(RESUME)
        p = profile_from_resume(resume, form_only_jobs=EXTRA)
        self.assertEqual([(e.employer, e.title) for e in p.experience],
                         [("Acme", "Analyst"), ("Gamma Lab", "UX Researcher"), ("Beta Co", "Associate"), ("Delta Care", "Technician")])
        gamma = p.experience[1]
        self.assertEqual((gamma.start.year, gamma.start.month, gamma.end.month, gamma.kind), (2025, 1, 3, "job"))
        self.assertEqual(gamma.bullets, ["Ran usability tests"])

    def test_resume_untouched_without_them(self):
        resume = Resume.model_validate(RESUME)
        self.assertEqual(len(profile_from_resume(resume).experience), 2)


if __name__ == "__main__":
    unittest.main()
