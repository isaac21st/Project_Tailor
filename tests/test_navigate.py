"""The forward button, picked from the page's own buttons (2026-12-27). The model chooses; code refuses anything that
sends, signs in or goes back, whatever the model says."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tailor.fill.navigate import pick_forward, safe  # noqa: E402


class Says:
    def __init__(self, reply):
        self.reply, self.prompts = reply, []

    def complete(self, prompt, **kw):
        self.prompts.append(prompt)
        return self.reply


class PickTests(unittest.TestCase):
    def test_one_forward_button_needs_no_model(self):
        self.assertEqual(pick_forward(None, ["Back", "Save draft", "Proceed to questions"]), 2)
        self.assertEqual(pick_forward(None, ["Go to step 3"]), 0)

    def test_the_model_picks_among_safe_buttons_only(self):
        m = Says('{"index": 0}')
        self.assertEqual(pick_forward(m, ["Back", "Onward", "Submit application"]), 1)
        self.assertNotIn("Submit", m.prompts[0])
        self.assertNotIn("Back", m.prompts[0])

    def test_nothing_safe_means_nothing_pressed(self):
        m = Says('{"index": 0}')
        self.assertIsNone(pick_forward(m, ["Submit", "Apply now", "Sign in", "Cancel", "Withdraw application"]))
        self.assertEqual(m.prompts, [])

    def test_a_bad_reply_presses_nothing(self):
        for reply in ('{"index": 7}', '{"index": null}', "not json", '{"index": true}'):
            self.assertIsNone(pick_forward(Says(reply), ["Onward", "Carry on"]), reply)

    def test_refused_words(self):
        for b in ("Submit", "Apply", "Log in", "Create account", "Save as draft", "Add another", "Upload resume",
                  "Accept all cookies", "I agree"):
            self.assertFalse(safe(b), b)
        for b in ("Onward", "Next", "Save and continue", "Continue →"):
            self.assertTrue(safe(b), b)


if __name__ == "__main__":
    unittest.main()
