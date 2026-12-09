"""Jump Associates' Jotform (2026-12-08, the person sent the page): 30-word boxes got 58-70 word drafts, "What'd you
leave off your resume?" got made-up answers (one copied the form's own example), the undergraduate school and major
were left blank, "City, State, USA" got the city alone, and a San Mateo office got No for a person fine with San
Francisco. Made-up people only."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_fill_answers import PROFILE, Scripted  # noqa: E402

from tailor.fill.answers import BEYOND_RESUME, NeedsApplicant, _cut_words, build_prompt, draft_answer, length_hint  # noqa: E402
from tailor.fill.forms import FormField  # noqa: E402
from tailor.fill.mapper import plan_fields_with_notes  # noqa: E402
from tailor.fill.profile import Education, Profile, YearMonth  # noqa: E402

LONG = ("I built a dashboard at Acme Corp that cut reporting time by 40% for the whole finance group. "
        "It meant the team spent their week on decisions instead of spreadsheets, which is the kind of change I want "
        "to make at your firm. I also led a 5-person team across 3 offices and kept everyone moving on one plan.")
PERSON = Profile(first_name="Sam", last_name="Lee", email="sam@lee.test", phone="555", city="Ann Arbor", state="Michigan",
                 country="United States",
                 education=[Education(school="Lakeview University", degree="Master of Science", field="Information",
                                      end=YearMonth(year=2027, month=5), expected=True),
                            Education(school="State University", degree="Bachelor of Arts", field="History",
                                      end=YearMonth(year=2021, month=6))])
STANDING = {"relocation_ok_cities": ["San Francisco", "New York"], "in_person_max_percent": 100, "guess_unanswered": "No"}
YN = [{"label": "Yes", "value": "Yes"}, {"label": "No", "value": "No"}]


def plan(label, type_="text", context="", options=None):
    f = FormField(id="q", label=label, type=type_, required=True, context=context, options=options or [])
    return plan_fields_with_notes([f], PERSON, None, url="https://form.jotform.com/1", standing=STANDING)[0][0]


class WordLimitTests(unittest.TestCase):
    def test_the_boxs_own_limit_is_a_wall(self):
        d = draft_answer(Scripted(LONG), PROFILE, "Business Strategy: What would you add?", max_words=30)
        self.assertLessEqual(len(d.text.split()), 30)
        self.assertTrue(any("30 words" in w for w in d.warnings))

    def test_the_limit_is_in_the_prompt(self):
        self.assertIn("at most 30 words", build_prompt(PROFILE, "Why us?", max_words=30))

    def test_cut_keeps_whole_sentences(self):
        self.assertEqual(_cut_words("One two three. Four five six seven.", 5), "One two three.")
        self.assertEqual(_cut_words("One two three four five six seven.", 4), "One two three four.")

    def test_a_short_answer_is_left_alone(self):
        d = draft_answer(Scripted("I cut reporting time by 40% at Acme Corp."), PROFILE, "What would you add?", max_words=30)
        self.assertEqual(d.text, "I cut reporting time by 40% at Acme Corp.")


class BeyondResumeTests(unittest.TestCase):
    def test_what_you_left_off_your_resume_is_yours(self):
        for q in ("Business Strategy: What'd you leave off your resume?", "Design: What did you leave off your resume?",
                  "Tell us something we might not see in your resume"):
            self.assertTrue(BEYOND_RESUME.search(q), q)
            with self.assertRaises(NeedsApplicant):
                draft_answer(Scripted(LONG), PROFILE, q)

    def test_the_forms_example_is_marked_as_an_example(self):
        prompt = build_prompt(PROFILE, "Design: what else?", hint="Think: “I fill notebooks with sketches.”")
        self.assertIn("its examples are not the applicant's facts", prompt)


class JumpFieldTests(unittest.TestCase):
    def test_undergraduate_school_and_major(self):
        self.assertEqual(plan("Undergraduate School Name").value, "State University")
        self.assertEqual(plan("Undergraduate Major(s)").value, "History")
        self.assertNotEqual(plan("Undergraduate Minors, Concentrations, Certificates").value, "History")

    def test_city_state_usa(self):
        a = plan("Where are you currently based?", context="Please tell us by listing your location: City, State, USA")
        self.assertEqual(a.value, "Ann Arbor, MI, USA")

    def test_a_bay_area_office_for_someone_fine_with_san_francisco(self):
        q = "Our offices are in San Mateo, California. Are you able to work from this amazing place?"
        self.assertEqual(plan(q, "select", options=YN).value, "Yes")


class EveryPostingTests(unittest.TestCase):
    """The same fixes on other sites' wordings (the person, 2026-12-08: "make sure this applies to all job postings")."""

    def test_limits_written_in_the_question(self):
        for text, words in (("Please answer in 100 words or less", 100), ("30-word limit", 30), ("Word limit: 150", 150),
                            ("(150 word max)", 150)):
            self.assertEqual(length_hint(text)[1], words, text)
        self.assertEqual(length_hint("Character limit: 1,000")[2], 1000)
        d = draft_answer(Scripted(LONG), PROFILE, "Why this role? (25-word limit)")
        self.assertLessEqual(len(d.text.split()), 25)

    def test_city_and_state_in_one_box(self):
        for label in ("Current location (City, State)", "What city and state do you live in?", "City, State"):
            self.assertEqual(plan(label).value, "Ann Arbor, MI", label)
        self.assertEqual(plan("City").value, "Ann Arbor")

    def test_undergraduate_degree_and_yes_no(self):
        self.assertEqual(plan("Undergrad degree").value, "Bachelor of Arts")
        for q in ("Have you completed your undergraduate degree?", "Do you have an undergraduate degree?"):
            self.assertEqual(plan(q, "select", options=YN).value, "Yes", q)

    def test_an_office_in_any_metro_on_the_list(self):
        standing = dict(STANDING, relocation_ok_cities=["San Francisco", "New York", "Seattle"])
        old = dict(STANDING)
        STANDING.update(standing)
        try:
            for q in ("Are you able to work from our Jersey City office?", "Are you able to work on-site in our Redmond office?"):
                self.assertEqual(plan(q, "select", options=YN).value, "Yes", q)
            self.assertNotEqual(plan("Are you able to work from our Denver office?", "select", options=YN).source, "profile")
        finally:
            STANDING.clear()
            STANDING.update(old)

    def test_a_place_name_in_a_yes_no_question_is_not_a_box(self):
        a = plan("Are you able to work from our Kansas City office?", "select", options=YN)
        self.assertIn(a.value, ("Yes", "No"))  # never the person's own city


if __name__ == "__main__":
    unittest.main()
