"""Close matches in a site's own list, and the person's own picks remembered for next time.

(2026-12-03, the person on a Workday form: "it struggled to find business and info tech as the major".) Workday sites
each have their own list of fields of study, often without the resume's wording: "Business Administration" may only be
"Business", "History" only "History and Archaeology". Two things help:

- `close_option`: an option that says the same thing more broadly or more fully, judged by words: every word of the
  option is in the answer ("Business" for "Business Administration") or every word of the answer is in the option
  ("History and Archaeology" for "History"). A list option sharing only one word ("Information Security" for
  "Information Technology") is never taken.
- `learned`: when Tailor could not pick and the person picked by hand, their pick is kept (in the data folder, never in
  the code) and tried first on the next site with the same list wording.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from .forms import FieldOption

_FILLER = {"and", "of", "the", "in", "for", "general", "studies", "study", "science", "sciences", "other", "major", "b",
           "ba", "bs", "ma", "ms", "mba", "degree"}
CLOSE_KEYS = ("edu_field", "edu_minor", "field_of_study", "major")


def _words(s: str) -> set[str]:
    return {w for w in re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).split() if len(w) > 1 and w not in _FILLER}


def close_option(value: str, options: list[FieldOption]) -> FieldOption | None:
    want = _words(value)
    if not want:
        return None
    fuller = [(len(_words(o.label) - want), o) for o in options if _words(o.label) and want <= _words(o.label)]
    if fuller:  # every word of the answer is in it: fewest extra words first
        return min(fuller, key=lambda x: x[0])[1]
    broader = [(len(_words(o.label)), o) for o in options if _words(o.label) and _words(o.label) <= want]
    if broader:  # every word of it is in the answer: the one that keeps most of the answer
        return max(broader, key=lambda x: x[0])[1]
    return None


def path_for(profile_dir: Path) -> Path:
    return Path(profile_dir) / "list_picks.json"


def _key(value: str) -> str:
    return " ".join(sorted(_words(value))) or (value or "").strip().lower()


def load(profile_dir: Path) -> dict:
    p = path_for(profile_dir)
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except ValueError:
        return {}


def learned(profile_dir: Path, key: str, value: str, options: list[FieldOption]) -> FieldOption | None:
    """The person's earlier pick for this answer, if this list has it (most recent pick first)."""
    picks = load(profile_dir).get(key or "", {}).get(_key(value), [])
    by = {o.label.strip().lower(): o for o in options}
    return next((by[p.strip().lower()] for p in reversed(picks) if p.strip().lower() in by), None)


def remember(profile_dir: Path, key: str, value: str, label: str) -> None:
    label = (label or "").strip()
    if not label or not value.strip():
        return
    data = load(profile_dir)
    row = data.setdefault(key or "", {}).setdefault(_key(value), [])
    if label in row:
        row.remove(label)
    row.append(label)
    del row[:-8]
    p = path_for(profile_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
