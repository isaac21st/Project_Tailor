"""Netflix's self-ID lists (2026-12-01): saved "Male" / "East Asian" tick the "Man" / "Asian" boxes, and the veteran
list's "neither a protected or non-protected US veteran" is the saved "I am not a protected veteran"."""
import unittest

from tailor.fill.forms import FieldOption, FormField
from tailor.fill.mapper import match_option, plan_field
from tailor.fill.profile import Profile

STANDING = {"sexual_orientation": "Heterosexual", "gender": "Male", "race": "East Asian", "veteran": "I am not a protected veteran"}
GENDER_Q = "Which gender identities do you most identify with? Please select all that apply."
RACE_Q = "Which race or ethnicity best describes you? Please select all that apply."


def box(label, name, q):
    return FormField(id=label, label=label, name=name, type="checkbox", context=q, required=True)


class SelfIdCheckboxes(unittest.TestCase):
    def plan(self, f):
        return plan_field(f, Profile.model_construct(), {}, "https://explore.jobs.netflix.net/careers/apply", STANDING)

    def test_gender_boxes(self):
        kinds = {o: self.plan(box(o, "Self_ID_gender", GENDER_Q)).kind for o in ("Man", "Woman", "Agender", "Non-binary")}
        self.assertEqual(kinds, {"Man": "check", "Woman": "skip", "Agender": "skip", "Non-binary": "skip"})

    def test_race_boxes(self):
        kinds = {o: self.plan(box(o, "Self_ID_raceEthnicity", RACE_Q)).kind
                 for o in ("Asian", "White", "Southeast Asian", "Black or African American")}
        self.assertEqual(kinds, {"Asian": "check", "White": "skip", "Southeast Asian": "skip",
                                 "Black or African American": "skip"})

    def test_orientation_boxes(self):
        q = "Which sexual orientations do you most identify with? Please select all that apply."
        kinds = {o: self.plan(box(o, "Self_ID_Questions_US_sexualOrientation", q)).kind
                 for o in ("Heterosexual", "Gay", "I choose not to disclose")}
        self.assertEqual(kinds, {"Heterosexual": "check", "Gay": "skip", "I choose not to disclose": "skip"})

    def test_orientation_select(self):
        f = FormField(id="o", label="What is your sexual orientation?", type="select",
                      options=[FieldOption(value=v, label=v) for v in ("Gay", "Heterosexual", "Prefer not to say")])
        a = self.plan(f)
        self.assertEqual((a.kind, a.value), ("select", "Heterosexual"))

    def test_fallback_wordings(self):
        def pick(v, opts):
            o = match_option(v, [FieldOption(value=x, label=x) for x in opts])
            return o and o.label
        self.assertEqual(pick("East Asian", ["East Asian", "Asian", "White"]), "East Asian")  # its own words first
        self.assertEqual(pick("East Asian", ["White", "Asian"]), "Asian")
        self.assertEqual(pick("East Asian", ["White (Not Hispanic or Latino)", "Asian (Not Hispanic or Latino)"]),
                         "Asian (Not Hispanic or Latino)")
        self.assertEqual(pick("Heterosexual", ["Gay", "Straight", "Bisexual"]), "Straight")
        self.assertEqual(pick("Male", ["Woman", "Man", "Non-binary"]), "Man")
        self.assertIsNone(pick("Asian", ["East Asian", "South Asian"]))  # never narrower than the answer

    def test_not_veteran_never_ticks_protected_box(self):
        f = box("Protected veteran", "veteran_status", "Veteran status")
        self.assertNotEqual(self.plan(f).kind, "check")

    def test_netflix_veteran_wording(self):
        opts = ["I am a US veteran in a non-protected status", "I am a US veteran in a protected status",
                "I am neither a protected or non-protected US veteran", "I choose not to disclose"]
        pick = match_option("I am not a protected veteran", [FieldOption(value=o, label=o) for o in opts])
        self.assertEqual(pick.label, opts[2])


if __name__ == "__main__":
    unittest.main()
