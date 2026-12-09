"""Never fill a real application with the example person (2026-12-08: a friend's install filled her forms wrongly).

`scripts/new_profile.py` without --resume copies the made-up example person (examples/profile) into the data folder,
and older installs copied the example's address, GPA and schools even with a resume. Those values look real to a form.
This reads the example files themselves (nothing about anyone is written here) and says what of them is still in the
profile Tailor would fill from."""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

from ..config import PROJECT_ROOT
from .profile import Profile

EXAMPLES = PROJECT_ROOT / "examples" / "profile"


def _norm(s: str | None) -> str:
    return re.sub(r"[^a-z0-9@.]+", " ", (s or "").lower()).strip()


@lru_cache(maxsize=1)
def _example_marks() -> dict[str, str]:
    """What only the example person has: name, email, phone, street address, postal code."""
    marks: dict[str, str] = {}
    try:
        resume = json.loads((EXAMPLES / "base_resume.json").read_text(encoding="utf-8"))
        header = resume.get("header") or {}
        marks["name"] = _norm(header.get("name"))
        for c in header.get("contact") or []:
            t = (c or {}).get("text") or ""
            if "@" in t:
                marks["email"] = _norm(t)
            elif re.search(r"\d{3}\D*\d{3}\D*\d{4}", t):
                marks["phone"] = re.sub(r"\D", "", t)
    except (OSError, ValueError):
        pass
    try:
        extras = json.loads((EXAMPLES / "profile_overrides.json").read_text(encoding="utf-8")).get("extras") or {}
        marks["address"] = _norm(extras.get("address"))
        marks["postal_code"] = _norm(extras.get("postal_code"))
    except (OSError, ValueError):
        pass
    return {k: v for k, v in marks.items() if v}


def example_left(profile: Profile) -> list[str]:
    """The example person's details still in this profile ("name", "email", ...); empty when it is the person's own."""
    marks = _example_marks()
    mine = {
        "name": _norm(profile.full_name),
        "email": _norm(profile.email),
        "phone": re.sub(r"\D", "", profile.phone or ""),
        "address": _norm(profile.address),
        "postal_code": _norm(profile.postal_code),
    }
    return [k for k, v in marks.items() if v and mine.get(k) == v]


def example_message(left: list[str]) -> str:
    words = {"name": "name", "email": "email", "phone": "phone number", "address": "street address", "postal_code": "ZIP code"}
    what = ", ".join(words.get(k, k) for k in left)
    if "name" in left or "email" in left:
        return ("Your profile is still the example person (their " + what + "), so Tailor fills nothing. Make your own: "
                "run scripts/new_profile.py --resume your_resume.pdf, then add your address on the Desk's My info tab.")
    return ("Your profile still has the example person's " + what + ", so Tailor fills nothing. Put in your own on the "
            "Desk's My info tab (http://127.0.0.1:8765/desk), then fill again.")
