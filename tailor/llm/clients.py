"""Model access behind one small interface, so Qwen can be swapped for Llama (or anything else).

Four adapters:
  * HttpChatClient - any OpenAI-compatible endpoint (Ollama, llama.cpp server, LM Studio)
  * AnthropicClient - Claude through Anthropic's official library, only when the person sets it up (their resume
    facts and the postings then leave the Mac); the key comes from <data_dir>/anthropic_key.txt or $ANTHROPIC_API_KEY
  * ShellClient    - a console command that reads the prompt on stdin and prints the reply
  * StubClient     - canned replies, for building and testing without a model
"""
from __future__ import annotations

import re
import subprocess
from typing import Protocol

import httpx

from ..config import ModelSettings

_THINK = re.compile(r"<think>.*?</think>\s*", re.DOTALL)


def strip_think(text: str) -> str:
    """Qwen3 can emit a <think>...</think> block before its answer; drop it."""
    return _THINK.sub("", text).strip()


class LLMClient(Protocol):
    def complete(
        self,
        prompt: str,
        *,
        system: str | None = None,
        json_mode: bool = False,
        max_tokens: int = 1024,
        temperature: float = 0.2,
    ) -> str: ...


class HttpChatClient:
    def __init__(self, base_url: str, model: str, timeout_s: float = 600.0, think: bool = False):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_s = timeout_s
        self.think = think

    def complete(self, prompt, *, system=None, json_mode=False, max_tokens=1024, temperature=0.2):
        messages = ([{"role": "system", "content": system}] if system else []) + [
            {"role": "user", "content": prompt}
        ]
        body = {
            "model": self.model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        if not self.think:
            body["reasoning_effort"] = "none"  # Ollama: turns Qwen3's thinking off; other servers ignore it
        r = httpx.post(f"{self.base_url}/chat/completions", json=body, timeout=self.timeout_s)
        r.raise_for_status()
        choice = r.json()["choices"][0]
        text = strip_think(choice["message"].get("content") or "")
        if not text and choice.get("finish_reason") == "length":
            # a thinking-only model (e.g. Ollama's qwen3:4b, now Qwen3-4B-Thinking-2507) spent the whole budget thinking
            raise RuntimeError(f"{self.model} used all {max_tokens} tokens before answering; use an instruct model "
                               "such as qwen3:4b-instruct")
        return text


class AnthropicClient:
    """Claude through Anthropic's official Python library (`anthropic`). Used only when the person turns it on.

    Credentials: `api_key` (from <data_dir>/anthropic_key.txt or $ANTHROPIC_API_KEY), else whatever the library finds
    itself (an `ant auth login` sign-in). Identical requests are answered once per server run (tailoring builds two
    versions of a resume and asks the same thing for both). Each call's token use goes to `usage_log`, so the cost
    can be checked."""

    def __init__(self, model: str = "claude-opus-5-5", api_key: str = "", timeout_s: float = 120.0,
                 effort: str = "medium", usage_log=None, sdk=None):
        if sdk is None:
            import anthropic as sdk  # the official library; pip install anthropic
        self.model, self.effort, self.usage_log = model, effort, usage_log
        self._client = sdk.Anthropic(api_key=api_key, timeout=timeout_s) if api_key else sdk.Anthropic(timeout=timeout_s)
        self._memo: dict[tuple, str] = {}

    def _create(self, **kw):
        try:  # a refusal is retried on another Claude model by Anthropic's server (server-side fallbacks)
            return self._client.beta.messages.create(betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kw)
        except TypeError:  # an older library without the parameter
            return self._client.messages.create(**kw)

    def complete(self, prompt, *, system=None, json_mode=False, max_tokens=1024, temperature=0.2):
        # temperature is not sent: current Claude models reject it. Thinking is on; it needs room besides the answer.
        content = prompt + ("\n\nReply with one JSON object only, no other text." if json_mode else "")
        key = (system or "", content)
        if key in self._memo:
            return self._memo[key]
        kw = dict(model=self.model, max_tokens=max(max_tokens, 1024) + 8000, output_config={"effort": self.effort},
                  messages=[{"role": "user", "content": content}])
        if system:
            kw["system"] = system
        r = self._create(**kw)
        self._log(r)
        if r.stop_reason == "refusal":
            raise RuntimeError("Claude declined this request")
        text = "".join(b.text for b in r.content if b.type == "text").strip()
        if json_mode:  # a ```json fence around the object
            text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
        if r.stop_reason == "max_tokens":
            raise RuntimeError("Claude ran out of room before finishing")
        self._memo[key] = text
        return text

    def _log(self, r) -> None:
        if not self.usage_log:
            return
        import json, time
        from pathlib import Path

        u = getattr(r, "usage", None)
        row = {"t": time.strftime("%Y-%m-%d %H:%M:%S"), "model": getattr(r, "model", self.model),
               "in": getattr(u, "input_tokens", 0), "out": getattr(u, "output_tokens", 0)}
        try:
            with Path(self.usage_log).open("a", encoding="utf-8") as f:
                f.write(json.dumps(row) + "\n")
        except OSError:
            pass


def claude_usage(usage_log) -> dict:
    """Token use and a rough cost from the usage log, today and in all (Claude Opus 5.5: $4 in / $20 out per million)."""
    import json, time
    from pathlib import Path

    today, out = time.strftime("%Y-%m-%d"), {"today": {"calls": 0, "usd": 0.0}, "total": {"calls": 0, "usd": 0.0}}
    p = Path(usage_log)
    for line in (p.read_text(encoding="utf-8").splitlines() if p.exists() else []):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        usd = row.get("in", 0) * 4e-6 + row.get("out", 0) * 20e-6
        for k in ("total", "today") if row.get("t", "").startswith(today) else ("total",):
            out[k]["calls"] += 1
            out[k]["usd"] = round(out[k]["usd"] + usd, 4)
    return out


class ShellClient:
    def __init__(self, command: list[str], timeout_s: float = 600.0):
        if not command:
            raise ValueError("ShellClient needs a command, e.g. ['python', 'run_qwen.py']")
        self.command = command
        self.timeout_s = timeout_s

    def complete(self, prompt, *, system=None, json_mode=False, max_tokens=1024, temperature=0.2):
        full = f"{system}\n\n{prompt}" if system else prompt
        done = subprocess.run(
            self.command,
            input=full,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=self.timeout_s,
            check=True,
        )
        return strip_think(done.stdout)


class FallbackClient:
    """Ask `primary`; when it cannot be reached, ask `fallback` instead and leave `primary` alone for `retry_s`.
    Used for the keyword-wording model fine-tuned on this Mac (scripts/finetune): when its server is not running,
    wordings come from the regular model as before."""

    def __init__(self, primary: LLMClient, fallback: LLMClient, retry_s: float = 600.0):
        self.primary, self.fallback, self.retry_s = primary, fallback, retry_s
        self._down_until = 0.0

    @property
    def model(self) -> str:
        import time

        return getattr(self.fallback if time.time() < self._down_until else self.primary, "model", "")

    def complete(self, prompt, *, system=None, json_mode=False, max_tokens=1024, temperature=0.2):
        import time

        if time.time() >= self._down_until:
            try:
                return self.primary.complete(prompt, system=system, json_mode=json_mode, max_tokens=max_tokens,
                                             temperature=temperature)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                self._down_until = time.time() + self.retry_s
        return self.fallback.complete(prompt, system=system, json_mode=json_mode, max_tokens=max_tokens,
                                      temperature=temperature)


class StubClient:
    """Returns canned text: a fixed string, or the first value whose key appears in the prompt."""

    def __init__(self, canned: str | dict[str, str] = "[stub reply]"):
        self.canned = canned
        self.calls: list[str] = []

    def complete(self, prompt, *, system=None, json_mode=False, max_tokens=1024, temperature=0.2):
        self.calls.append(prompt)
        if isinstance(self.canned, str):
            return self.canned
        for key, reply in self.canned.items():
            if key in prompt:
                return reply
        return "[stub reply]"


def claude_key(data_dir) -> str:
    """The person's Anthropic key: <data_dir>/anthropic_key.txt, else $ANTHROPIC_API_KEY ("" = let the library look)."""
    import os
    from pathlib import Path

    f = Path(data_dir) / "anthropic_key.txt" if data_dir else None
    if f and f.exists() and f.read_text(encoding="utf-8").strip():
        return f.read_text(encoding="utf-8").strip()
    return os.environ.get("ANTHROPIC_API_KEY", "")


def claude_client(data_dir=None, model: str = "claude-opus-5-5", timeout_s: float = 180.0) -> "AnthropicClient":
    from pathlib import Path

    log = Path(data_dir) / "logs" / "claude_usage.jsonl" if data_dir else None
    return AnthropicClient(model, claude_key(data_dir), timeout_s, usage_log=log)


def make_client(m: ModelSettings, data_dir=None) -> LLMClient:
    if m.kind == "http":
        return HttpChatClient(m.base_url, m.model, m.timeout_s, m.think)
    if m.kind == "anthropic":
        return claude_client(data_dir, m.model if m.model.startswith("claude") else "claude-opus-5-5", m.timeout_s)
    if m.kind == "shell":
        return ShellClient(m.command, m.timeout_s)
    if m.kind == "stub":
        return StubClient()
    raise ValueError(f"Unknown model kind: {m.kind!r} (use 'http', 'anthropic', 'shell' or 'stub')")
