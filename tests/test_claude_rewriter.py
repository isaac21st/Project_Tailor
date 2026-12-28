"""The Claude client: official library calls, no temperature, refusals and fallbacks, one call per identical request,
token log; and the server hands the rewriter to tailoring. No network: a fake `anthropic` module stands in."""
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tailor.llm.clients import AnthropicClient, claude_usage  # noqa: E402


def fake_sdk(replies, calls, fallbacks_ok=True):
    def make(text, stop="end_turn"):
        return types.SimpleNamespace(stop_reason=stop, model="claude-opus-5-5",
                                     usage=types.SimpleNamespace(input_tokens=1000, output_tokens=500),
                                     content=[types.SimpleNamespace(type="thinking", thinking=""),
                                              types.SimpleNamespace(type="text", text=text)])

    def create(**kw):
        calls.append(kw)
        r = replies.pop(0)
        return make(*r) if isinstance(r, tuple) else make(r)

    def beta_create(betas=None, fallbacks=None, **kw):
        if not fallbacks_ok:
            raise TypeError("unexpected keyword argument 'fallbacks'")
        return create(betas=betas, fallbacks=fallbacks, **kw)

    class Anthropic:
        def __init__(self, **kw):
            self.init = kw
            self.messages = types.SimpleNamespace(create=create)
            self.beta = types.SimpleNamespace(messages=types.SimpleNamespace(create=beta_create))
    return types.SimpleNamespace(Anthropic=Anthropic)


class ClientTests(unittest.TestCase):
    def test_request_shape_and_memo(self):
        calls = []
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "u.jsonl"
            c = AnthropicClient(api_key="k", usage_log=log, sdk=fake_sdk(['```json\n{"a": 1}\n```'], calls))
            self.assertEqual(c.complete("hi", system="sys", json_mode=True, temperature=0.4), '{"a": 1}')
            self.assertEqual(c.complete("hi", system="sys", json_mode=True), '{"a": 1}')  # memo: no second call
            self.assertEqual(len(calls), 1)
            kw = calls[0]
            self.assertNotIn("temperature", kw)
            self.assertEqual(kw["model"], "claude-opus-5-5")
            self.assertEqual(kw["fallbacks"], "default")
            self.assertEqual(kw["output_config"], {"effort": "medium"})
            self.assertGreater(kw["max_tokens"], 8000)
            use = claude_usage(log)
            self.assertEqual(use["today"]["calls"], 1)
            self.assertAlmostEqual(use["today"]["usd"], 0.014)

    def test_refusal_and_old_library(self):
        calls = []
        c = AnthropicClient(api_key="k", sdk=fake_sdk([("", "refusal")], calls))
        with self.assertRaises(RuntimeError):
            c.complete("x")
        calls = []
        c = AnthropicClient(api_key="k", sdk=fake_sdk(["ok"], calls, fallbacks_ok=False))
        self.assertEqual(c.complete("x"), "ok")
        self.assertNotIn("fallbacks", calls[0])

    def test_rewrite_uses_checks(self):
        """A Claude rewrite that adds a number is refused by the same checks as before."""
        from tailor.jobs.text import clean_job_text
        from tailor.resume.rewrite import rewrite_resume

        from test_rewrite import one_entry_resume

        r = one_entry_resume(["Built dashboards for 3 clinics to track weekly intake", "Interviewed staff about scheduling"])
        reply = json.dumps({"bullets": [{"text": "Built dashboards for 5 clinics to track weekly intake"},
                                        {"text": "Interviewed staff to understand scheduling needs"}]})
        c = AnthropicClient(api_key="k", sdk=fake_sdk([reply], []))
        job = clean_job_text("Product Analyst\nRequirements\n- Experience understanding user needs through research interviews\n" * 3)
        res = rewrite_resume(r, job, c)
        bullets = res.resume.sections[0].entries[0].roles[0].bullets
        self.assertIn("3 clinics", bullets[0])
        self.assertEqual(bullets[1], "Interviewed staff to understand scheduling needs")


if __name__ == "__main__":
    unittest.main()
