"""Which button on an application step goes forward, when the page's buttons have no usual name ("Proceed to
questions", "Save & go to step 3", an arrow): read the way Claude reads a page (2026-12-27, the person: "make tailor
work more like claude"). The model only picks from the buttons the page shows, and code refuses anything that sends,
signs in, deletes or goes back, whatever the model says. Nothing personal is sent: button words and headings only."""
from __future__ import annotations

import json
import re

from ..llm import LLMClient

# never a step's forward button, whatever it is called (the extension's NEVER_PRESS and FINAL_TEXT, and more)
NEVER = re.compile(r"\b(?:submit|apply|send|finish|complete|confirm|sign|log ?in|log ?out|register|create (?:an )?account|"
                   r"delete|remove|withdraw|cancel|previous|back|exit|close|draft|later|upload|attach|add|edit|"
                   r"change|search|filter|sort|share|print|download|help|chat|menu|language|cookie|accept|decline|"
                   r"reject|agree|subscribe|skip to|view|show|hide|expand|collapse|more|less|select|choose|browse)\b", re.I)
FORWARD = re.compile(r"\b(?:next|continue|proceed|forward|go on|go to (?:the )?(?:next|step)|save (?:and|&) (?:continue|next|"
                     r"proceed|go on)|review|questions?|step \d)\b|[→›»>]\s*$", re.I)

SYSTEM = ("You look at the buttons on one page of a job application and say which one moves to the application's next "
          "page. Answer only with JSON {\"index\": N} using a number from the list, or {\"index\": null} when none of "
          "them does. Never choose a button that submits, applies, signs in, goes back, cancels, saves a draft, adds an "
          "entry or uploads.")


def safe(text: str) -> bool:
    t = re.sub(r"\s+", " ", text or "").strip()
    return 0 < len(t) <= 60 and not NEVER.search(t)


def pick_forward(client: LLMClient | None, buttons: list[str], headings: list[str] | None = None,
                 step: str = "") -> int | None:
    """The index (into `buttons`) of the button that goes to the next step, or None. Rules first: one safe button that
    reads as forward is the answer. Otherwise the model chooses among the safe ones only."""
    ok = [i for i, b in enumerate(buttons) if safe(b)]
    forward = [i for i in ok if FORWARD.search(buttons[i])]
    if len(forward) == 1:
        return forward[0]
    pool = forward or ok
    if not pool or client is None:
        return None
    listing = "\n".join(f"{n}. {buttons[i].strip()}" for n, i in enumerate(pool))
    prompt = (f"PAGE HEADINGS: {' | '.join(h.strip() for h in (headings or [])[:8] if h.strip()) or '(none)'}\n"
              f"CURRENT STEP: {step or '(not shown)'}\n"
              f"BUTTONS:\n{listing}\n"
              "Which button goes to the next page of the application? /no_think")
    try:
        raw = client.complete(prompt, system=SYSTEM, json_mode=True, max_tokens=40, temperature=0.0)
        m = re.search(r"\{.*\}", raw or "", re.S)
        n = json.loads(m.group(0)).get("index") if m else None
    except Exception:
        return None
    if isinstance(n, bool) or not isinstance(n, int) or not 0 <= n < len(pool):
        return None
    return pool[n]
