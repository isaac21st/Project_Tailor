"""The person's own detailed tailoring instructions, read by the model into choices the resume builder can make
(2026-12-02, the person: "they should tell the llm how to tailor their resumes (detailed instructions)").

The model never writes resume text here. It reads the instructions and picks only from what the person's resume already
has: which projects lead or stay off the page, which skills line leads, which themes weigh more, whether the headline
line is shown. Anything it cannot map to those (for example "add a bullet about X") comes back as `unmet`, so the
person sees what was not done instead of a resume with invented lines. Without a model, the same choices are found by
matching the instruction's words to entry titles, skills labels and themes.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

THEMES = {  # auto.CONCEPTS, described for the model
    "ux_research": "user research, usability, interviews",
    "design": "product or UX design, prototyping",
    "product": "product management, roadmaps, requirements",
    "data": "data analysis, SQL, analytics, dashboards",
    "strategy": "strategy, market analysis, business cases",
    "ai": "AI, machine learning, LLMs",
    "engineering": "engineering, software, technical work",
    "stakeholder": "stakeholders, cross-functional work, leadership",
    "operations": "operations, process improvement, supply chain",
    "healthcare": "healthcare, hospitals, clinical work",
    "finance": "finance, budgets, financial analysis",
    "education": "education, teaching, students",
    "customer": "customers, client service, customer experience",
}

SYSTEM = ("You turn a job seeker's tailoring instructions into choices from fixed lists. Use only names that appear in "
          "the lists, spelled exactly. Never invent entries, skills or facts. Reply with JSON only.")


@dataclass
class InstructionPlan:
    lead: list[str] = field(default_factory=list)  # project titles to show first
    skip: list[str] = field(default_factory=list)  # project titles to leave off
    skills_first: list[str] = field(default_factory=list)  # skills line labels to put first
    emphasize: list[str] = field(default_factory=list)  # THEMES keys to weigh more
    headline: str = ""  # "on" | "off" | "" (no say)
    unmet: list[str] = field(default_factory=list)  # parts of the instructions no choice above can do
    by_model: bool = False

    def empty(self) -> bool:
        return not (self.lead or self.skip or self.skills_first or self.emphasize or self.headline)

    def followed(self) -> list[str]:
        out = []
        if self.lead:
            out.append("led with " + ", ".join(self.lead))
        if self.skip:
            out.append("left off " + ", ".join(self.skip))
        if self.skills_first:
            out.append("skills led by " + ", ".join(self.skills_first))
        if self.emphasize:
            out.append("weighed " + ", ".join(t.replace("_", " ") for t in self.emphasize) + " more")
        if self.headline:
            out.append("headline line " + self.headline)
        return out


def choices_of(resume) -> tuple[list[str], list[str]]:
    """The project titles and skills labels the person's resume has: the only names a plan may use."""
    from .auto import _proj, _skills

    proj, sk = _proj(resume), _skills(resume)
    return ([e.title for e in (proj.entries if proj else [])], [ln.label for ln in (sk.lines if sk else [])])


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def _exact(names, allowed: list[str]) -> list[str]:
    by = {_norm(a): a for a in allowed}
    out = []
    for n in names if isinstance(names, list) else []:
        a = by.get(_norm(str(n)))
        if a is None:  # the model may shorten a long title: accept one unique title that contains it
            hits = [x for x in allowed if _norm(str(n)) and _norm(str(n)) in _norm(x)]
            a = hits[0] if len(hits) == 1 else None
        if a and a not in out:
            out.append(a)
    return out


def _clean(raw: dict, projects: list[str], skills: list[str]) -> InstructionPlan:
    p = InstructionPlan(
        lead=_exact(raw.get("lead"), projects), skip=_exact(raw.get("skip"), projects),
        skills_first=_exact(raw.get("skills_first"), skills),
        emphasize=[t for t in dict.fromkeys(str(x) for x in (raw.get("emphasize") or []) if isinstance(raw.get("emphasize"), list)) if t in THEMES],
        headline=raw.get("headline") if raw.get("headline") in ("on", "off") else "",
        unmet=[str(u)[:200] for u in (raw.get("unmet") or []) if isinstance(raw.get("unmet"), list) and str(u).strip()][:6])
    p.skip = [t for t in p.skip if t not in p.lead]
    return p


_SAY_NO = re.compile(r"\b(?:no|not|never|don'?t|do not|drop|remove|exclude|omit|skip|without|avoid|cut|hide)\b|"
                     r"\bleave\b.*\b(?:off|out)\b", re.I)


_GENERIC = {"study", "project", "projects", "group", "team", "case", "competition", "campus", "university", "college",
            "school", "company", "inc", "corp", "llc", "club", "program", "prototype", "research", "analysis", "global",
            "institute", "center", "health", "data", "the", "and", "for", "with", "intern", "internship", "consulting",
            "associate", "analyst", "manager", "lead", "student", "students", "work", "role", "story"}


def _distinct(title: str, others: list[str]) -> set[str]:
    """A title's own words: long enough, not generic, and in no other title ("pantry", "rental", "transit")."""
    rest = {w for o in others if o != title for w in _norm(o).split()}
    return {w for w in _norm(title).split() if len(w) > 3 and w not in _GENERIC and w not in rest}


_ASKS_NEW_WORDS = re.compile(r"\b(?:add|mention|write|include|say|claim|create|insert|put in|talk about|list)\b", re.I)


def by_rules(text: str, projects: list[str], skills: list[str]) -> InstructionPlan:
    """Without a model: a title, label or theme named in a sentence; a sentence with "don't / drop / leave out" skips."""
    p = InstructionPlan()
    for sentence in re.split(r"(?<=[.!?;\n])\s*", text or ""):
        low = _norm(sentence)
        if not low:
            continue
        neg = bool(_SAY_NO.search(sentence))
        before = (len(p.lead), len(p.skip), len(p.skills_first), len(p.emphasize), p.headline)
        said = set(low.split())
        for t in projects:
            if _norm(t) in low or _distinct(t, projects) & said:
                (p.skip if neg else p.lead).append(t)
        for lab in skills:
            if _norm(lab) and re.search(rf"\b{re.escape(_norm(lab))}\b", low) and "skill" in low and not neg:
                p.skills_first.append(lab)
        for k, desc in THEMES.items():
            names = {k.replace("_", " ")} | {d.strip() for d in desc.split(",")}
            if not neg and any(re.search(rf"\b{re.escape(_norm(n))}\b", low) for n in names if len(n) > 2):
                p.emphasize.append(k)
        if re.search(r"\b(?:headline|summary)\b", low):
            p.headline = "off" if neg else "on"
        if (len(p.lead), len(p.skip), len(p.skills_first), len(p.emphasize), p.headline) == before:
            p.unmet.append(sentence.strip().lstrip("-*• ").strip()[:200])  # nothing on the resume it could change
    p.lead, p.skip = list(dict.fromkeys(p.lead)), [t for t in dict.fromkeys(p.skip) if t not in p.lead]
    p.skills_first, p.emphasize = list(dict.fromkeys(p.skills_first)), list(dict.fromkeys(p.emphasize))
    p.unmet = [u for u in p.unmet if u][:6]
    return p


def _prompt(text: str, projects: list[str], skills: list[str]) -> str:
    themes = "\n".join(f"- {k}: {v}" for k, v in THEMES.items())
    return (f"MY TAILORING INSTRUCTIONS:\n{text.strip()[:4000]}\n\n"
            f"PROJECTS on my resume (exact titles):\n" + "\n".join(f"- {t}" for t in projects) +
            f"\n\nSKILLS LINES on my resume (exact labels):\n" + "\n".join(f"- {s}" for s in skills) +
            f"\n\nTHEMES (keys):\n{themes}\n\n"
            "Return JSON with these keys:\n"
            '"lead": project titles my instructions want shown first (best first),\n'
            '"skip": project titles my instructions want left off,\n'
            '"skills_first": skills line labels my instructions want first,\n'
            '"emphasize": theme keys my instructions want weighed more,\n'
            '"headline": "on" if I ask for a headline or summary line, "off" if I ask for none, else "",\n'
            '"unmet": each instruction that none of the above can do (for example writing new bullets), in a few words.\n'
            "Use [] or \"\" when my instructions say nothing about a key.")


def cache_path(data_dir: Path) -> Path:
    return Path(data_dir) / "desk" / "instruction_plans.json"


def plan_for(text: str, resume, client=None, data_dir: Path | None = None) -> InstructionPlan:
    """The plan for these instructions on this resume. The model's reading is kept, so the same instructions are read
    once; a model problem falls back to the rules."""
    text = (text or "").strip()
    if not text:
        return InstructionPlan()
    projects, skills = choices_of(resume)
    if client is None or type(client).__name__ == "StubClient":
        return by_rules(text, projects, skills)
    key = hashlib.sha1(json.dumps([text, projects, skills]).encode()).hexdigest()[:16]
    cache = {}
    path = cache_path(data_dir) if data_dir else None
    if path and path.exists():
        try:
            cache = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            cache = {}
    if key in cache:
        return InstructionPlan(**cache[key])
    try:
        raw = client.complete(_prompt(text, projects, skills), system=SYSTEM, json_mode=True, max_tokens=700, temperature=0.0)
        raw = raw[raw.find("{"): raw.rfind("}") + 1]
        plan = _clean(json.loads(raw), projects, skills)
        plan.by_model = True
        # a request for new words ("add a bullet about X", "mention Y") is never done: always say so, even when the
        # model missed it (qwen3:8b did, 2026-12-02)
        for u in by_rules(text, projects, skills).unmet:
            if _ASKS_NEW_WORDS.search(u) and not any(_norm(u)[:40] in _norm(m) or _norm(m)[:40] in _norm(u) for m in plan.unmet):
                plan.unmet.append(u)
        plan.unmet = plan.unmet[:6]
    except Exception:  # model down or bad JSON: the rules still follow what they can
        return by_rules(text, projects, skills)
    if path:
        cache[key] = asdict(plan)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(dict(list(cache.items())[-200:]), indent=1), encoding="utf-8")
    return plan
