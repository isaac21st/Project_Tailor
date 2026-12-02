"""A plan for each job on the Desk (2026-12-01, the person: "work directly with different types of roles, keep track of
jobs, dates, and resume/cover letter tailoring goals for each job").

- Role type: one of the person's career tracks (career_profile.json). Found from the posting's words unless the person
  chose one; the chosen one steers which evidence the tailored resume and the cover letter lead with.
- Goals: what the resume and the cover letter should do for this job ("lead with the Lakeside work"). The person can
  also keep default goals per role type. Order: an instruction typed now, then the job's own goal, then the role type's.
- Dates: deadline (the posting's, unless the person set one), follow-up, interviews; and a timeline of what happened.

Only the person's own words are stored here; nothing is invented. Goals steer tailoring, which stays truth-checked.
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path

from pydantic import BaseModel, Field

FOLLOW_UP_DAYS = 14  # a follow-up reminder this long after applying, unless the person set a date
MAX_EVENTS = 60


class Interview(BaseModel):
    date: str = Field(max_length=10)  # YYYY-MM-DD
    time: str = Field(default="", max_length=20)
    note: str = Field(default="", max_length=200)


GOAL_MAX = 4000  # detailed instructions are welcome (2026-12-02)


class TrackGoals(BaseModel):
    resume_goal: str = Field(default="", max_length=GOAL_MAX)
    cover_goal: str = Field(default="", max_length=GOAL_MAX)


class RoleTypeIn(BaseModel):
    """A role type the person pursues, made or changed on the Desk."""
    name: str | None = Field(default=None, max_length=80)
    keywords: list[str] | None = Field(default=None, max_length=30)  # job-title words that mark this kind of role
    lead_with: list[str] | None = Field(default=None, max_length=10)  # resume entries to lead with, best first
    emphasize: list[str] | None = Field(default=None, max_length=13)  # themes (instructions.THEMES) to weigh more
    resume_goal: str | None = Field(default=None, max_length=GOAL_MAX)
    cover_goal: str | None = Field(default=None, max_length=GOAL_MAX)


def iso_day(value: str, what: str) -> str:
    """"" or a real YYYY-MM-DD date; anything else is refused."""
    value = (value or "").strip()
    if not value:
        return ""
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise ValueError(f"{what} must be a date like 2026-12-15")


def dates_of(p: dict) -> dict:
    d = p.get("dates") or {}
    return {"deadline": d.get("deadline", ""), "follow_up": d.get("follow_up", ""), "interviews": list(d.get("interviews") or [])}


def deadline_of(p: dict) -> str:
    """The person's date wins over the one read from the posting."""
    return dates_of(p)["deadline"] or ((p.get("facts") or {}).get("deadline") or "")


def log_event(p: dict, what: str, when: datetime | None = None) -> None:
    ev = p.setdefault("events", [])
    ev.append({"at": (when or datetime.now()).isoformat(timespec="seconds"), "what": what[:200]})
    del ev[:-MAX_EVENTS]


def on_applied(p: dict, when: datetime | None = None) -> None:
    """Marked applied: a follow-up date two weeks on, unless the person already set one."""
    when = when or datetime.now()
    d = p.setdefault("dates", {})
    if not d.get("follow_up"):
        d["follow_up"] = (when.date() + timedelta(days=FOLLOW_UP_DAYS)).isoformat()
    log_event(p, "applied", when)


# ---- role types ----

def tracks_of(career) -> list:
    return list(getattr(career, "tracks", None) or [])


def role_type(p: dict, career) -> dict:
    """{id, name, auto}: the person's choice, else the track the posting reads as ("" when none fits)."""
    tracks = tracks_of(career)
    chosen = next((t for t in tracks if t.id == p.get("track")), None)
    if chosen is not None:
        return {"id": chosen.id, "name": chosen.name, "auto": False}
    if not tracks:
        return {"id": "", "name": "", "auto": True}
    from ..resume.career import best_track

    text = p.get("text") or ""
    t, strength = best_track(career, p.get("title") or "", f"{p.get('company') or ''} {text[:1500]}", text)
    return {"id": t.id, "name": t.name, "auto": True} if t is not None and strength > 0 else {"id": "", "name": "", "auto": True}


# ---- goals ----

def track_goals_path(data_dir: Path) -> Path:
    return Path(data_dir) / "desk" / "track_goals.json"


def load_track_goals(data_dir: Path) -> dict:
    path = track_goals_path(data_dir)
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        return {}


def save_track_goals(data_dir: Path, goals: dict) -> None:
    path = track_goals_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(goals, indent=1, ensure_ascii=False), encoding="utf-8")


def goals_for(p: dict, career, track_goals: dict, role: dict | None = None) -> dict:
    """The goals tailoring follows for this job, and where each came from ("job", "role type" or ""). `role`: its
    role type when already worked out."""
    rt = role or role_type(p, career)
    defaults = track_goals.get(rt["id"], {}) if rt["id"] else {}
    out = {"track": rt["id"] if not rt["auto"] else "", "role_type": rt}
    for kind in ("resume", "cover"):
        own = (p.get(f"{kind}_goal") or "").strip()
        fallback = (defaults.get(f"{kind}_goal") or "").strip()
        out[kind] = own or fallback
        out[f"{kind}_from"] = "job" if own else ("role type" if fallback else "")
    return out


# ---- what is coming up ----

def upcoming(items: list[dict], today: date | None = None, days: int = 21) -> list[dict]:
    """Deadlines (not yet applied), follow-ups (applied, no answer yet) and interviews from today to `days` ahead, and
    anything overdue. Sorted by date."""
    today = today or date.today()
    until = today + timedelta(days=days)
    out = []

    def add(day: str, kind: str, p: dict, note: str = "") -> None:
        try:
            d = date.fromisoformat(day)
        except (TypeError, ValueError):
            return
        if d > until:
            return
        out.append({"date": d.isoformat(), "kind": kind, "overdue": d < today, "days": (d - today).days,
                    "id": p["id"], "company": p.get("company", ""), "title": p.get("title", ""), "note": note})

    for p in items:
        stage, outcome = p.get("stage"), p.get("outcome") or ""
        if stage == "skipped" or outcome in ("rejected", "offer"):
            continue
        dl = deadline_of(p)
        if dl and stage in ("saved", "applying"):
            add(dl, "deadline", p)
        fu = dates_of(p)["follow_up"]
        if fu and stage == "applied" and not outcome:
            add(fu, "follow-up", p)
        for iv in dates_of(p)["interviews"]:
            if iv.get("date", "") >= today.isoformat():  # a past interview is not coming up
                add(iv["date"], "interview", p, " ".join(x for x in (iv.get("time", ""), iv.get("note", "")) if x))
    return sorted(out, key=lambda e: (e["date"], e["kind"]))


def plan_flags(p: dict, today: date | None = None) -> list[dict]:
    """Date flags for the Desk table: a follow-up due, an interview soon."""
    today = today or date.today()
    out = []
    fu = dates_of(p)["follow_up"]
    if fu and p.get("stage") == "applied" and not p.get("outcome"):
        try:
            days = (date.fromisoformat(fu) - today).days
            if days <= 0:
                out.append({"level": "amber", "text": "follow up now" if days == 0 else "follow-up overdue"})
        except ValueError:
            pass
    for iv in dates_of(p)["interviews"]:
        try:
            days = (date.fromisoformat(iv.get("date", "")) - today).days
        except ValueError:
            continue
        if 0 <= days <= 7:
            out.append({"level": "blue", "text": "interview today" if days == 0 else f"interview in {days} day{'s' if days != 1 else ''}"})
    return out


_SPACE = re.compile(r"[ \t]+")


def clean_goal(text: str) -> str:
    """Extra spaces go; the person's lines and blank lines between points stay (detailed instructions are lists)."""
    lines = [_SPACE.sub(" ", ln).strip() for ln in (text or "").replace("\r", "").split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def slug(name: str, taken: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "_", (name or "").lower()).strip("_")[:30] or "role"
    out, n = base, 2
    while out in taken:
        out, n = f"{base}_{n}", n + 1
    return out
