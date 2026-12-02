"""Tailor Desk: a queue of job postings (PDFs, links, or pages saved from the extension), each read for its facts and
tailored with the same truth-checked path the extension uses.

Where things live: <data_dir>/desk/postings.json (the queue, with each posting's text) and output/tailored/<id>.pdf (the
resumes). The page itself is desk.html, served at /desk on 127.0.0.1 only.

A link is opened by the local headless browser, because most career sites build the posting with JavaScript. Only
http(s) links to public hosts are opened. That is the one time the Desk reaches outside this computer, and only for a
link the person pasted.
"""
from __future__ import annotations

import io
import ipaddress
import json
import re
import secrets
import socket
import tempfile
import threading
import time
import zipfile
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import httpx
from fastapi import Depends, FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel, Field

from ..config import Settings, apply_environment
from ..jobs import clean_job_text, extract_facts, load_job_text
from ..resume.career import CareerProfile, load_career, path_for as career_path
from . import plans

PAGE = Path(__file__).with_name("desk.html")
STAGES = ("saved", "applying", "applied", "skipped")
OUTCOMES = ("", "rejected", "interview", "offer")  # what came of an application: "" is no answer yet
MAX_TEXT = 40000
ALLOW_PRIVATE_HOSTS = False  # tests serve postings from 127.0.0.1

# Same idea as the extension's postingOnlyText(): start at the qualifications heading and go out until the job title is
# inside, then only while the text barely grows, so a list of other jobs beside the posting is left out.
_POSTING_JS = r"""
() => {
  // Workday marks the posting itself: use it, not the cookie banner and menus around it
  const wdTitle = document.querySelector("[data-automation-id='jobPostingHeader']");
  const wdBody = document.querySelector("[data-automation-id='jobPostingDescription']");
  if (wdBody && wdBody.innerText.length > 300) {
    const info = document.querySelector("[data-automation-id='job-posting-details']");
    return { text: [wdTitle ? wdTitle.innerText : "", info ? info.innerText : "", wdBody.innerText].join("\n\n"),
             title: wdTitle ? wdTitle.innerText.trim() : document.title, site: "", pageTitle: document.title };
  }
  const words = /qualifications|requirements|what we require|responsibilit|what you(?:'|’)ll do|what you will do|about the (?:job|role)|the role\b|who you are|what we(?:'re| are) looking for|what we value|your impact|duties/i;  // same list as the extension's POSTING_WORDS
  const head = [...document.querySelectorAll("h1,h2,h3,h4,h5,h6,strong,b")]
    .find((e) => e.textContent.length < 80 && words.test(e.textContent));
  let node = head, title = "";
  if (head) {
    while (node.parentElement && node.parentElement !== document.body) {
      const up = node.parentElement;
      if (node.querySelector("h1,h2") && up.innerText.length > node.innerText.length * 1.1) break;
      node = up;
    }
    const t = node.querySelector("h1,h2");
    title = t ? t.innerText.trim() : "";
  }
  const text = head && node.innerText.length > 800 ? node.innerText : document.body.innerText;
  const site = document.querySelector("meta[property='og:site_name']");
  const h1 = document.querySelector("h1");
  return { text, title: title || (h1 ? h1.innerText.trim() : "") || document.title,
           site: site ? site.content : "", pageTitle: document.title };
}
"""


class AddRequest(BaseModel):
    url: str = ""
    title: str = ""
    text: str = Field(default="", max_length=MAX_TEXT * 2)
    source: str = "link"


class AppliedRequest(BaseModel):
    url: str = Field(default="", max_length=2000)
    title: str = Field(default="", max_length=300)
    page_text: str = Field(default="", max_length=20000)
    host: str = Field(default="", max_length=200)
    answers: list[dict] = Field(default_factory=list, max_length=30)  # what the person sent in free-text boxes
    resume_id: str = Field(default="", pattern=r"^(?:[0-9a-f]{12})?$")  # the tailored resume the form got ("" = default)
    # the posting page the extension saw on this site before the form: a role not on the Desk is added from it
    posting_url: str = Field(default="", max_length=2000)
    posting_title: str = Field(default="", max_length=300)
    posting_text: str = Field(default="", max_length=20000)


class AppliedListRequest(BaseModel):
    """Workday's Candidate Home: the person's submitted applications on that site, as the page lists them."""
    url: str = Field(default="", max_length=2000)
    page_text: str = Field(default="", max_length=30000)


class BankDecision(BaseModel):
    original: str = Field(min_length=1, max_length=1000)
    text: str = Field(min_length=1, max_length=1000)
    status: str = Field(pattern=r"^(?:approved|rejected|proposed)$")


class AiWordingDecision(BaseModel):
    original: str = Field(min_length=1, max_length=1000)
    term: str = Field(min_length=1, max_length=80)
    status: str = Field(pattern=r"^(?:auto|rejected)$")


class AiWordingSettings(BaseModel):
    enabled: bool


class PatchRequest(BaseModel):
    stage: str | None = None
    outcome: str | None = None
    letter: str | None = Field(default=None, max_length=6000)  # the person's own cover letter body; "" goes back to drafting one
    title: str | None = Field(default=None, max_length=200)
    company: str | None = Field(default=None, max_length=120)
    notes: str | None = Field(default=None, max_length=2000)
    # the job's plan (2026-12-01): role type (a career track id, "" = from the posting), goals, dates
    track: str | None = Field(default=None, max_length=40)
    resume_goal: str | None = Field(default=None, max_length=plans.GOAL_MAX)
    cover_goal: str | None = Field(default=None, max_length=plans.GOAL_MAX)
    deadline: str | None = Field(default=None, max_length=10)
    follow_up: str | None = Field(default=None, max_length=10)
    interviews: list[plans.Interview] | None = Field(default=None, max_length=20)


class TailorAsk(BaseModel):
    instruction: str = Field(default="", max_length=4000)


# ----------------------------------------------------------------------------------------------- reading postings

def _public_http_url(url: str) -> str:
    u = urlparse(url.strip())
    if u.scheme not in ("http", "https") or not u.hostname:
        raise HTTPException(status_code=422, detail="only http(s) links can be read")
    if not ALLOW_PRIVATE_HOSTS:
        try:
            addrs = {ai[4][0] for ai in socket.getaddrinfo(u.hostname, None)}
        except OSError:
            raise HTTPException(status_code=422, detail=f"cannot find {u.hostname}")
        for a in addrs:
            ip = ipaddress.ip_address(a.split("%")[0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                raise HTTPException(status_code=422, detail="that link points inside this computer or network")
    return url.strip()


def fetch_posting(url: str, settings: Settings) -> dict:
    """Open the link in the local headless browser and keep only the posting."""
    from playwright.sync_api import sync_playwright

    apply_environment(settings)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        try:
            page = browser.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            got: dict = {}
            for _ in range(12):  # career sites build the posting after load: wait for its heading, up to ~12 s
                page.wait_for_timeout(1000)
                got = page.evaluate(_POSTING_JS)
                if len(got.get("text", "")) > 1500 and re.search(r"qualifications|requirements|require|responsibilit",
                                                                 got["text"], re.I):
                    break
            got["final_url"] = page.url
            return got
        finally:
            browser.close()


EXTENSION_DIR = Path(__file__).resolve().parent.parent.parent / "extension"


def greenhouse_form(url: str, settings, company: str = "") -> str | None:
    """Stripe, Roblox, Databricks... show Greenhouse postings on their own sites ("stripe.com/jobs/...?gh_jid=N"),
    where the form sits behind their Apply button. Greenhouse serves the same form directly given the company's
    board name, which the role search knows."""
    from ..jobs.search import SearchStore, job_key

    host = (urlparse(url).hostname or "")
    m = re.search(r"gh_jid=(\d+)", url)
    if not m or host.endswith("greenhouse.io"):
        return None
    key = job_key(url)
    try:
        results = list(SearchStore(settings.data_dir).load()["results"].values())
    except Exception:
        results = []
    boards = [r["company"] for r in results if r.get("source") == "greenhouse" and job_key(r.get("url", "")) == key]
    # not in the search results: the site's own name is usually the board ("careers.roblox.com" -> "roblox")
    parts = [x for x in host.split(".") if x not in ("www", "careers", "jobs", "com", "io", "co", "org", "net")]
    boards += parts[-1:]
    # or the employer's whole name ("IXL Learning" -> "ixllearning", on ixl.com, 2026-11-03)
    if (slug := re.sub(r"[^a-z0-9]", "", company.lower())):
        boards.append(slug)
    for board in dict.fromkeys(boards):
        form = f"https://job-boards.greenhouse.io/embed/job_app?for={board}&token={m[1]}"
        try:  # only a form that is really there: a wrong board name sends you to some board's job list
            r = httpx.get(form, timeout=8, follow_redirects=True)
            if r.status_code == 200 and "/embed/job_app" in str(r.url) and "Job Application for" in r.text:
                return form
        except httpx.HTTPError:
            continue
    return None


def greenhouse_own_form(url: str) -> str | None:
    """A Greenhouse job link that sends visitors on to the company's own careers page (Keystone, Altman Solon,
    2026-11-22: there the form sits in a frame below every other opening): Greenhouse's own copy of the form."""
    u = urlparse(url or "")
    m = re.match(r"/([\w-]+)/jobs/(\d+)", u.path)
    if not ((u.hostname or "").endswith("greenhouse.io") and m and "embed" not in u.path):
        return None
    try:
        r = httpx.get(url.split("#")[0], timeout=8, follow_redirects=True)
    except httpx.HTTPError:
        return None
    if (r.url.host or "").endswith("greenhouse.io"):
        return None  # the posting and its form are on Greenhouse already
    host = "job-boards.eu.greenhouse.io" if ".eu." in (u.hostname or "") else "job-boards.greenhouse.io"
    return f"https://{host}/embed/job_app?for={m.group(1)}&token={m.group(2)}"


def greenhouse_meta(url: str) -> dict:
    """The real job title and employer for a Greenhouse link, from Greenhouse's public API: the printed page starts
    with a team blurb ("About the Team") and the URL only has the board's slug ("doordashusa")."""
    u = urlparse(url or "")
    m = re.match(r"/([\w-]+)/jobs/(\d+)", u.path)
    if not ((u.hostname or "").endswith("greenhouse.io") and m):
        return {}
    board, job = m.groups()
    api = "https://boards.eu.greenhouse.io" if ".eu.greenhouse.io" in (u.hostname or "") else "https://boards-api.greenhouse.io"
    out = {}
    try:
        r = httpx.get(f"{api}/v1/boards/{board}/jobs/{job}", timeout=8)
        if r.status_code == 200:
            out["title"] = (r.json().get("title") or "").strip()
            # the posting alone: a company site that shows Greenhouse jobs prints its menus and every other opening
            # around it (2026-11-22: Keystone, Altman Solon)
            loc = ((r.json().get("location") or {}).get("name") or "").strip()  # the API's text leaves out where the job is
            out["text"] = (f"Location: {loc}\n\n" if loc else "") + _html_text(r.json().get("content") or "")
        r = httpx.get(f"{api}/v1/boards/{board}", timeout=8)
        if r.status_code == 200:  # "DoorDash USA" -> "DoorDash"
            out["company"] = re.sub(r",? (?:USA|US|Inc\.?|LLC)$", "", (r.json().get("name") or "").strip())
    except (httpx.HTTPError, ValueError):
        pass
    return {k: v for k, v in out.items() if v}


def _html_text(h: str) -> str:
    from ..jobs.search import _text

    return _text(h)


def workable_meta(url: str) -> dict:
    """The real title and employer for a Workable link (apply.workable.com/<account>/j/<code>): its page is titled
    "Description" and its site "Apply" (2026-11-22, Pathstone Partners)."""
    u = urlparse(url or "")
    m = re.match(r"/([\w-]+)/j/(\w+)", u.path)
    if u.hostname != "apply.workable.com" or not m:
        return {}
    account, code = m.groups()
    out = {}
    try:
        r = httpx.get(f"https://apply.workable.com/api/v2/accounts/{account}/jobs/{code}", timeout=8)
        if r.status_code == 200:
            body = r.json()
            out["title"] = (body.get("title") or "").strip()
            where = ", ".join(x for x in ((body.get("location") or {}).get(k) for k in ("city", "region", "country")) if x)
            out["text"] = ((f"Location: {where}\n\n" if where else "") +
                           "\n".join(_html_text(body.get(k) or "") for k in ("description", "requirements", "benefits")).strip())
        r = httpx.get(f"https://apply.workable.com/api/v1/accounts/{account}", timeout=8)
        if r.status_code == 200:
            out["company"] = (r.json().get("name") or "").strip()
    except (httpx.HTTPError, ValueError):
        pass
    return {k: v for k, v in out.items() if v}


# a page that stopped the reader instead of showing the posting (Cloudflare and the like)
_BLOCKED = re.compile(r"sorry, you have been blocked|attention required|access denied|verify you are (?:a )?human|"
                      r"checking your browser|enable javascript and cookies to continue|request unsuccessful|"
                      r"are you still with us|your session (?:has )?(?:expired|timed out)", re.I)  # Oracle's timeout page (Amex)


def blocked_page(text: str, title: str = "") -> bool:
    return bool(_BLOCKED.search(title or "") or (_BLOCKED.search((text or "")[:600]) and len(text or "") < 3000))


def clean_board_title(title: str) -> str:
    """"Carpedia International Job Board - Operations Consultant (US) | Carpedia International Careers" ->
    "Operations Consultant (US)": a page title that wraps the role in the board's name."""
    parts = [x.strip() for x in re.split(r"\s+[|\u2013\u2014-]\s+", title or "") if x.strip()]
    if len(parts) < 2:
        return title
    board = re.compile(r"\b(?:job board|careers?|jobs|career page|apply)\b", re.I)
    keep = [x for x in parts if not board.search(x)]
    if len(keep) == len(parts):  # nothing names the board: "Product Manager - Growth" is the title
        return title
    return keep[0] if keep else title


def spaced_name(slug: str, text: str) -> str:
    """"bluematterconsulting" -> "Blue Matter" when the posting writes the name in words: a run of capitalized words
    in the text that spells the start of the one-word guess."""
    key = re.sub(r"[^a-z0-9]", "", (slug or "").lower())
    if len(key) < 6 or " " in (slug or "").strip():
        return slug
    best = ""
    for m in re.finditer(r"\b[A-Z][\w&]*(?:\s+[A-Z][\w&]*){1,3}\b", text or ""):
        words = m.group(0).split()
        for i in range(len(words) - 1):  # "At Health Advances": the name may start after the first word
            for n in range(len(words), i + 1, -1):
                cand = " ".join(words[i:n])
                flat = re.sub(r"[^a-z0-9]", "", cand.lower())
                if len(flat) >= 6 and key.startswith(flat) and len(cand) > len(best):
                    best = cand
                    break
    return best or slug


def spelled_as_posted(name: str, text: str) -> str:
    """The employer's own spelling when the posting uses it ("Openai" -> "OpenAI", "Scaleai" stays a guess)."""
    if not name or not text:
        return name
    m = re.search(r"\b(" + re.escape(name) + r")\b", text, re.I)
    got = m.group(1) if m else ""
    mixed = got and got != got.lower() and (got != got.upper() or len(got) <= 4)  # "OpenAI", "PwC"; never "CHARTIS"
    return got if mixed else name


def company_from(url: str, site: str = "", text: str = "") -> str:
    """A best guess at the employer, for the table only (the person can edit it)."""
    guess = _company_guess(url, site, text)
    if site and re.search(r"\b(?:job board|careers?)\b", guess, re.I):  # "Carpedia International Job Board - ..."
        guess = re.split(r"\s+(?:job board|careers?)\b", guess, flags=re.I)[0].strip() or guess
    return spelled_as_posted(spaced_name(guess, text), text)


def _board_name(slug: str) -> str:
    from ..jobs.search import company_name  # one list of proper names (OpenAI, DoorDash, Scale AI...)

    return company_name({"company": slug}) if slug.lower() != "embed" else ""


def _company_guess(url: str, site: str = "", text: str = "") -> str:
    if site and site.lower() not in {"linkedin", "indeed", "greenhouse", "lever", "workday", "glassdoor"}:
        return site.strip()[:80]
    u = urlparse(url or "")
    host, parts = (u.hostname or "").lower(), [p for p in u.path.split("/") if p]
    if host.endswith("greenhouse.io") and parts:
        return _board_name(parts[0])
    if host == "jobs.lever.co" and parts:
        return _board_name(parts[0])
    if host.endswith("myworkdayjobs.com"):
        from ..jobs.search import company_name  # one list of proper names (NVIDIA, PwC, Capital One...)

        return company_name({"company": host.split(".")[0]})
    if host.endswith("ashbyhq.com") and parts:
        return _board_name(parts[0])
    if host.endswith("smartrecruiters.com") and parts:  # jobs.smartrecruiters.com/RolandBerger/744...
        return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", parts[0]).replace("-", " ")
    if host.endswith(".csod.com"):  # simon-kucher.csod.com
        return host.split(".")[0].replace("-", " ").title()
    if "google.com" in host and "/careers" in u.path:
        return "Google"
    for end, name in (("amazon.jobs", "Amazon"), ("jobs.netflix.net", "Netflix"), ("careers.microsoft.com", "Microsoft"),
                      ("metacareers.com", "Meta"), ("jobs.apple.com", "Apple")):
        if host == end or host.endswith("." + end):
            return name  # big tech's own careers sites (2026-11-24: "Amazon Jobs", "Apply", "Careers at Netflix")
    if host:
        name = host.removeprefix("www.").removeprefix("careers.").removeprefix("jobs.").split(".")[0]
        name = re.sub(r"^lifeat(?=\w{3})", "", name)  # lifeattiktok.com
        if name == "tiktok":
            return "TikTok"
        return name.replace("-", " ").title()
    m = re.search(r"\babout ([A-Z][\w&.\- ]{1,40})\b", text or "")
    return m.group(1).strip() if m else ""


# Printed career pages start with the site's menu, icon-font characters and buttons before the job title.
_ICONS = re.compile(r"[\ue000-\uf8ff]")
_NAV = re.compile(r"\b(?:careers|job search|saved jobs|apply(?: now| for this job)?|share|back to|search results|sign in|"
                  r"save|see all|locations?|job description|caution|recommended|menu)\b", re.I)
_ROLE = re.compile(r"\b(?:manager|consultant|associate|analyst|engineer|designer|researcher|scientist|intern(?:ship)?|lead|"
                   r"director|specialist|strategist|owner|architect|developer|officer|coordinator|product|program)\b", re.I)


def _title_from_text(text: str) -> str:
    lines = [re.sub(r"\s+", " ", _ICONS.sub(" ", ln)).strip() for ln in (text or "").splitlines()]
    lines = [ln for ln in lines if ln][:40]
    for i, line in enumerate(lines):
        words = line.split()
        letters = sum(c.isalpha() for c in line) / max(len(line), 1)
        if not (2 <= len(words) <= 12 and 6 <= len(line) <= 120 and letters > 0.6):
            continue
        if len(_NAV.findall(line)) >= 1 and not _ROLE.search(line) or re.search(r"https?://|^page \d|\|", line, re.I):
            continue
        # a title split over two lines ("Strategy& Deals Strategy Senior" / "Associate - Summer/Fall 2027")
        if not _ROLE.search(line) and i + 1 < len(lines) and _ROLE.search(lines[i + 1]) and len(lines[i + 1]) < 60:
            return f"{line} {lines[i + 1]}"[:200]
        return line
    return "Untitled posting"


def company_from_file(name: str, text: str) -> str:
    """People name posting files after the employer ("accenture_digital_assets_consultant.pdf"): use that first word
    when the posting says it too, spelled the way the posting spells it (PwC, not Pwc)."""
    first = re.split(r"[_\-\s.]+", Path(name).stem)[0]
    if len(first) < 2:
        return ""
    m = re.search(r"\b(" + re.escape(first) + r")\b", text or "", re.I)
    return m.group(1) if m else ""


def facts_of(text: str) -> dict:
    """What matters before applying: deadline, years asked for, sponsorship, pay, on-site days."""
    f = extract_facts(clean_job_text(text))
    years = sorted({y.years for y in f.min_years if 1 <= y.years <= 15})
    return {
        "deadline": f.deadline.isoformat() if f.deadline else None,
        "min_years": years[-1] if years else None,
        "sponsorship": f.sponsorship,
        "sponsorship_quote": f.sponsorship_quote,
        "salary_min": f.salary_min, "salary_max": f.salary_max,
        "onsite_days_min": f.onsite_days_min,
        "mba_required": f.mba_required,
        "travel_max_pct": f.travel_max_pct,
    }


def flags_of(p: dict, today: date | None = None) -> list[dict]:
    """Short warnings for the table: {level: red|amber|blue, text}."""
    today = today or date.today()
    f, out = p.get("facts") or {}, []
    deadline = plans.deadline_of(p)  # the person's date wins over the posting's
    if deadline and p.get("stage") in ("saved", "applying", None):
        days = (date.fromisoformat(deadline) - today).days
        if days < 0:
            out.append({"level": "red", "text": "deadline passed"})
        elif days <= 7:
            out.append({"level": "amber", "text": f"due in {days} day{'s' if days != 1 else ''}"})
    if f.get("min_years") and f["min_years"] >= 3:
        out.append({"level": "amber", "text": f"{f['min_years']}+ years asked"})
    if f.get("sponsorship") == "restricted":
        out.append({"level": "red", "text": "no sponsorship"})
    elif f.get("sponsorship") == "limited":
        out.append({"level": "blue", "text": "limited sponsorship"})
    if f.get("mba_required"):
        out.append({"level": "blue", "text": "MBA required"})
    if f.get("onsite_days_min"):
        out.append({"level": "blue", "text": f"{f['onsite_days_min']} days on-site"})
    if len(p.get("text", "")) < 800:
        out.append({"level": "amber", "text": "little posting text found"})
    return out + plans.plan_flags(p, today)


# ----------------------------------------------------------------------------------------------- storage

class DeskStore:
    def __init__(self, settings: Settings):
        self.path = settings.data_dir / "desk" / "postings.json"
        self.lock = threading.Lock()

    def load(self) -> list[dict]:
        if not self.path.exists():
            return []
        return json.loads(self.path.read_text(encoding="utf-8"))

    def save(self, items: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(items, indent=1, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    def find(self, items: list[dict], pid: str) -> dict:
        for it in items:
            if it["id"] == pid:
                return it
        raise HTTPException(status_code=404, detail="no such posting")


def outcome_of(p: dict) -> str:
    """What came of it: the choice made on the Desk, or a rejection already written in the notes."""
    return p.get("outcome") or ("rejected" if re.match(r"\s*rejected\b", p.get("notes") or "", re.I) else "")


def _summary(p: dict) -> dict:
    """A posting for the table: everything except its full text."""
    out = {k: v for k, v in p.items() if k != "text"}
    out["chars"] = len(p.get("text", ""))
    out["flags"] = flags_of(p)
    out["outcome"] = outcome_of(p)
    out["dates"] = plans.dates_of(p)
    out["deadline"] = plans.deadline_of(p)
    for k in ("track", "resume_goal", "cover_goal"):
        out.setdefault(k, "")
    out.setdefault("events", [])
    return out


def _new(text: str, *, url: str = "", title: str = "", company: str = "", source: str, file: str = "") -> dict:
    text = re.sub(r"\n{3,}", "\n\n", (text or "").strip())[:MAX_TEXT]
    return {
        "id": secrets.token_hex(5), "added": datetime.now().isoformat(timespec="seconds"), "source": source,
        "url": url, "file": file, "title": (title or _title_from_text(text)).strip()[:200],
        "company": (company or company_from(url, text=text)).strip()[:120], "text": text, "facts": facts_of(text),
        "stage": "saved", "status": "new", "result": None, "instruction": "", "notes": "",
        "track": "", "resume_goal": "", "cover_goal": "", "dates": {}, "events": [{"at": datetime.now().isoformat(timespec="seconds"), "what": "saved"}],
    }


_STOP = set("the and for with our you your a an of to in at on job jobs careers apply application".split())


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z][a-z&+]{2,}", (text or "").lower()) if w not in _STOP}


# a role on Workday's Candidate Home with a status that means it was sent (not "Draft" / "In Progress")
_SENT_STATUS = re.compile(r"\b(?:submitted|in review|under (?:review|consideration)|application received|received|"
                          r"interview(?:ing)?|offer|not selected|no longer under consideration|closed|withdrawn)\b", re.I)
_DRAFT_STATUS = re.compile(r"\b(?:draft|in progress|continue application|incomplete)\b", re.I)


def listed_as_applied(items: list[dict], url: str, page_text: str) -> list[dict]:
    """Desk postings on this Workday site that its Candidate Home lists as sent (Huron and Accenture, 2026-10-30: the
    person landed there after submitting, and nothing marked the roles applied). Only the same site, only a title that
    appears whole on the page with a sent status right after it."""
    host = (urlparse(url).hostname or "").lower()
    low = (page_text or "").lower()
    out = []
    for p in items:
        if p.get("stage") == "applied" or (urlparse(p.get("url") or "").hostname or "").lower() != host:
            continue
        title = (p.get("title") or "").strip().lower()
        if len(title) < 6:
            continue
        for m in re.finditer(re.escape(title), low):
            after = low[m.end(): m.end() + 200]
            sent, draft = _SENT_STATUS.search(after), _DRAFT_STATUS.search(after)
            if sent and (not draft or sent.start() < draft.start()):  # this role's own status: the first one after it
                out.append(p)
                break
    return out


def match_applied(items: list[dict], url: str, title: str, page_text: str) -> dict | None:
    """Which Desk posting a confirmation page belongs to. The same posting link (or the same job number on the same
    site) decides; otherwise the posting's title must appear on the page, on the same site. No guess beyond that."""
    u = urlparse(url)
    host, path = (u.hostname or "").removeprefix("www."), u.path
    ids = set(re.findall(r"\d{5,}", url))
    page = (title + "\n" + page_text[:6000]).lower()
    best, best_score = None, 0.0
    from ..jobs.search import job_key

    key = job_key(url)
    if re.match(r"(?:gh|wd|id):", key):  # the same Greenhouse job number (or Workday / Lever / Ashby id) on any site:
        for p in items:                   # careers.roblox.com/jobs/8143976 and greenhouse.io/embed/...token=8143976
            if job_key(p.get("url") or "") == key:
                return p
    for p in items:
        pu = urlparse(p.get("url") or "")
        phost = (pu.hostname or "").removeprefix("www.")
        if not phost:
            continue
        same_site = phost == host or phost.split(".")[-2:] == host.split(".")[-2:]
        if not same_site:
            continue
        if ids & set(re.findall(r"\d{5,}", p["url"])) or (pu.path and pu.path.rstrip("/") and path.startswith(pu.path.rstrip("/"))):
            return p
        tw = _words(p.get("title", ""))
        if tw:
            score = len(tw & _words(page)) / len(tw)
            if score > best_score:
                best, best_score = p, score
    return best if best_score >= 0.8 else None


# ---- the application tracker: an Excel sheet rewritten from the Desk whenever something is marked applied ----
TRACKER_NAME = "Application_Tracker.xlsx"


def _quals_and_description(text: str) -> tuple[str, str]:
    from ..resume.rewrite import qualifications

    job = clean_job_text(text or "")
    quals = "\n".join(f"• {q}" for q in qualifications(job, limit=14))
    duties = "\n".join(job.of_kind("responsibilities")) or job.body_text()
    return quals[:4000], re.sub(r"\n{3,}", "\n\n", duties).strip()[:4000]


def _resume_cell(p: dict, res: dict) -> str:
    """Which resume the application got: the one the extension attached (with its ATS keyword match), else the Desk's."""
    if "sent_resume" in p:
        if not p["sent_resume"]:
            return "default resume"
        ats = f" (ATS {p['sent_ats']}%)" if p.get("sent_ats") else ""
        return f"tailored {p['sent_resume']}.pdf{ats}"
    return f"tailored {res['id']}.pdf" if res.get("id") else "default"


def write_tracker(settings: Settings, items: list[dict]) -> Path:
    """Application_Tracker.xlsx: one row per posting marked applied, newest first."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    rows = sorted((p for p in items if p.get("stage") == "applied"),
                  key=lambda p: p.get("applied_at") or p.get("added", ""), reverse=True)
    wb = Workbook()
    ws = wb.active
    ws.title = "Applications"
    head = ["Date applied", "Company", "Job title", "Link", "Qualifications", "Description", "Deadline", "Resume"]
    ws.append(head)
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="4F46E5")
    for p in rows:
        quals, desc = _quals_and_description(p.get("text", ""))
        res = p.get("result") or {}
        ws.append([(p.get("applied_at") or "")[:10], p.get("company", ""), p.get("title", ""), p.get("url", ""), quals, desc,
                   (p.get("facts") or {}).get("deadline") or "", _resume_cell(p, res)])
        if p.get("url"):
            ws.cell(row=ws.max_row, column=4).hyperlink = p["url"]
            ws.cell(row=ws.max_row, column=4).font = Font(color="1D4ED8", underline="single")
    for col, width in zip("ABCDEFGH", (13, 18, 38, 40, 70, 70, 12, 22)):
        ws.column_dimensions[col].width = width
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.alignment = Alignment(wrap_text=True, vertical="top")
    ws.freeze_panes = "A2"
    path = settings.data_dir / TRACKER_NAME
    tmp = path.with_suffix(".tmp.xlsx")
    wb.save(tmp)
    tmp.replace(path)
    return path


def add_posting_record(store: "DeskStore", text: str, *, url: str = "", title: str = "", company: str = "",
                       source: str = "link") -> dict:
    """Put one posting on the Desk (or return the one already there for this link)."""
    with store.lock:
        items = store.load()
        if url:
            for old in items:
                if old.get("url") == url:
                    return dict(_summary(old), duplicate=True)
        p = _new(text, url=url, title=title, company=company, source=source)
        items.insert(0, p)
        store.save(items)
    print(f"desk: added {source} posting {p['id']} ({len(p['text'])} chars)", flush=True)
    return _summary(p)


def tailor_desk_posting(store: "DeskStore", run_tailor, pid: str, instruction: str = "", goals: dict | None = None) -> dict:
    """Tailor the resume to one Desk posting (the same truth-checked path the extension uses) and keep the result.
    `goals`: the job's plan (plans.goals_for): its resume goal steers when nothing is typed, its role type always."""
    p = store.find(store.load(), pid)
    goals = goals or {}
    res = run_tailor(SimpleNamespace(url=p.get("url") or f"desk:{p['file'] or pid}", title=p["title"],
                                     page_text=p["text"], instruction=instruction or goals.get("resume", ""),
                                     track=goals.get("track", ""), typed=bool(instruction.strip())))
    with store.lock:
        items = store.load()
        p = store.find(items, pid)
        p["result"] = res.model_dump()
        p["instruction"] = instruction
        p["status"] = "tailored" if res.applied else "not tailored"
        plans.log_event(p, "resume tailored" if res.applied else "resume not tailored")
        store.save(items)
    return _summary(p)


# ----------------------------------------------------------------------------------------------- routes

MY_INFO = ("address", "address2", "city", "state", "postal_code", "country", "phone_type", "how_heard", "available_start", "preferred_name",
           "github_url", "gpa", "high_school_year", "languages", "interviewed_at", "relatives_at", "government_official",
           "conflict_of_interest")


class CareerText(BaseModel):
    text: str = Field(max_length=200_000)


class MyInfo(BaseModel):
    address: str = Field(default="", max_length=200)
    address2: str = Field(default="", max_length=100)
    city: str = Field(default="", max_length=100)
    state: str = Field(default="", max_length=100)
    postal_code: str = Field(default="", max_length=20)
    country: str = Field(default="", max_length=100)
    phone_type: str = Field(default="", max_length=40)
    how_heard: str = Field(default="", max_length=100)
    available_start: str = Field(default="", pattern=r"^(\d{4}-\d{2}-\d{2})?$")  # earliest start, from a date box
    preferred_name: str = Field(default="", max_length=60)
    github_url: str = Field(default="", max_length=200)
    gpa: str = Field(default="", pattern=r"^(?:[0-4](?:\.\d{1,2})?(?:/4(?:\.0)?)?)?$")
    high_school_year: str = Field(default="", pattern=r"^(?:(?:19|20)\d{2})?$")
    languages: str = Field(default="", max_length=200)
    interviewed_at: str = Field(default="", max_length=400)
    relatives_at: str = Field(default="", max_length=400)
    government_official: str = Field(default="", pattern=r"^(?:Yes|No)?$")
    conflict_of_interest: str = Field(default="", pattern=r"^(?:Yes|No)?$")


def register_desk(app: FastAPI, settings: Settings, require_token, run_tailor, browser_lock: threading.Lock,
                  token: str, profile=None, ai_fill=None, ai_state: dict | None = None) -> None:
    store = DeskStore(settings)
    auth = [Depends(require_token)]

    @app.get("/desk", response_class=HTMLResponse)
    def desk_page() -> HTMLResponse:
        # The page carries the token so it can call the API from the same origin. Other sites cannot read it: the
        # server answers only 127.0.0.1 (Host header checked) and sends no CORS headers to web pages.
        html = PAGE.read_text(encoding="utf-8").replace("__TAILOR_TOKEN__", token)
        return HTMLResponse(html, headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY",
                                           "Referrer-Policy": "no-referrer"})

    # ---- the wordings bank: other wordings of the same facts, used only once the person approves them ----
    bank_path = settings.profile_dir / "phrase_bank.json"

    @app.get("/api/bank", dependencies=auth)
    def get_bank() -> dict:
        bank = json.loads(bank_path.read_text(encoding="utf-8")) if bank_path.exists() else {"bullets": []}
        over_path = settings.profile_dir / "profile_overrides.json"
        over = json.loads(over_path.read_text(encoding="utf-8")) if over_path.exists() else {}
        return {"bullets": [{"entry": b.get("entry", ""), "role": b.get("role", ""), "original": b["original"],
                             "variants": [{"angle": v.get("angle", ""), "text": v["text"], "status": v.get("status", "")}
                                          for v in b.get("variants", [])]} for b in bank.get("bullets", [])],
                "confirmed_skills": over.get("confirmed_skills", [])}

    @app.post("/api/bank/decide", dependencies=auth)
    def decide_wording(req: BankDecision) -> dict:
        """Approve or reject one wording. An approved one must still pass the fact check against its original."""
        from ..resume.rewrite import check_bullet
        from ..resume.rules import load_rules

        bank = json.loads(bank_path.read_text(encoding="utf-8"))
        for b in bank.get("bullets", []):
            if b["original"] != req.original:
                continue
            for v in b.get("variants", []):
                if v["text"] == req.text:
                    if req.status == "approved" and (why := check_bullet(b["original"], v["text"], load_rules(settings.profile_dir).protect)):
                        raise HTTPException(status_code=422, detail=f"this wording fails the fact check: {why}")
                    v["status"] = req.status
                    v["decided"] = datetime.now().isoformat(timespec="seconds")
                    tmp = bank_path.with_suffix(".tmp")
                    tmp.write_text(json.dumps(bank, indent=2, ensure_ascii=False), encoding="utf-8")
                    tmp.replace(bank_path)
                    print(f"bank: {req.status} a wording for {b.get('entry', '')[:40]}", flush=True)
                    return {"ok": True, "status": req.status}
        raise HTTPException(status_code=404, detail="no such wording")

    # ---- AI keyword wordings (resume/wordings.py): used automatically when a posting asks for their keyword ----
    @app.get("/api/ai-wordings", dependencies=auth)
    def get_ai_wordings() -> dict:
        from ..resume import wordings
        from ..resume.auto import load_bank
        from ..resume.rules import load_rules

        protect = load_rules(settings.profile_dir).protect
        items = []
        for it in wordings.load_store(settings):
            if not it.get("text"):
                continue
            term = wordings._term(it["term"])
            why = wordings.check_weave(it["source"], it["text"], term, protect)[1] if term else "unknown keyword"
            if not why and not wordings._still_evidenced(term, it["source"]):
                why = "this keyword would overstate what the bullet shows"
            items.append({"original": it["original"], "term": it["term"], "text": it["text"], "source": it["source"],
                          "status": it.get("status", ""), "problem": why or ""})
        base = None
        try:
            from ..resume.schema import Resume

            base = Resume.model_validate_json((settings.profile_dir / "base_resume.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        todo = len(wordings.missing(settings, base, load_bank(settings))) if base else 0
        failed = sum(1 for it in wordings.load_store(settings) if it.get("status") == "failed")
        return {"enabled": wordings.enabled(settings), "items": items, "missing": todo, "failed": failed,
                "running": bool((ai_state or {}).get("running")), "available": ai_fill is not None}

    @app.post("/api/ai-wordings/decide", dependencies=auth)
    def decide_ai_wording(req: AiWordingDecision) -> dict:
        from ..resume import wordings

        if not wordings.set_status(settings, req.original, req.term, req.status):
            raise HTTPException(status_code=404, detail="no such wording")
        print(f"ai wordings: {req.status} the '{req.term}' wording", flush=True)
        return {"ok": True}

    @app.post("/api/ai-wordings/settings", dependencies=auth)
    def ai_wordings_settings(req: AiWordingSettings) -> dict:
        path = settings.profile_dir / "profile_overrides.json"
        over = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        over["ai_wordings"] = req.enabled
        path.write_text(json.dumps(over, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"ai wordings: {'on' if req.enabled else 'off'}", flush=True)
        return {"enabled": req.enabled}

    @app.post("/api/ai-wordings/refresh", dependencies=auth)
    def refresh_ai_wordings() -> dict:
        """Write the missing wordings now, in the background (about half a minute each with the local model)."""
        if ai_fill is None:
            raise HTTPException(status_code=503, detail="no writing model is running")
        return {"started": bool(ai_fill())}

    @app.get("/api/desk/postings", dependencies=auth)
    def list_postings(track: str = "", stage: str = "") -> list[dict]:
        """Every posting, or only one role type (track id) and/or one stage."""
        career, goals = _career(), plans.load_track_goals(settings.data_dir)
        out = [_planned(p, career, goals) for p in store.load() if not stage or p.get("stage") == stage]
        return [p for p in out if not track or p["role_type"]["id"] == track]

    @app.get("/api/desk/postings/{pid}", dependencies=auth)
    def get_posting(pid: str) -> dict:
        p = store.find(store.load(), pid)
        return dict(_planned(p), text=p["text"])

    @app.get("/api/desk/tracks", dependencies=auth)
    def list_tracks() -> list[dict]:
        """The role types (career tracks), each with its default goals and how many jobs of each stage it has."""
        career, goals = _career(), plans.load_track_goals(settings.data_dir)
        items = [_planned(p, career, goals) for p in store.load()]
        out = []
        for t in plans.tracks_of(career):
            mine = [p for p in items if p["role_type"]["id"] == t.id]
            out.append({"id": t.id, "name": t.name, "positioning": getattr(t, "positioning", ""), "custom": t.custom,
                        "keywords": list(t.role_terms), "lead_with": list(t.evidence), "emphasize": list(t.emphasize),
                        "resume_goal": goals.get(t.id, {}).get("resume_goal", ""),
                        "cover_goal": goals.get(t.id, {}).get("cover_goal", ""),
                        "jobs": len(mine), "by_stage": {st: sum(p.get("stage") == st for p in mine) for st in STAGES}})
        return out

    @app.put("/api/desk/tracks/{tid}/goals", dependencies=auth)
    def put_track_goals(tid: str, body: plans.TrackGoals) -> dict:
        """Default resume and cover-letter goals for every job of this role type (a job's own goal wins)."""
        if tid not in {t.id for t in plans.tracks_of(_career())}:
            raise HTTPException(status_code=404, detail="no such role type")
        goals = plans.load_track_goals(settings.data_dir)
        goals[tid] = {"resume_goal": plans.clean_goal(body.resume_goal), "cover_goal": plans.clean_goal(body.cover_goal)}
        plans.save_track_goals(settings.data_dir, goals)
        return {"id": tid, **goals[tid]}

    def _save_career_raw(raw: dict) -> None:
        parsed = CareerProfile.model_validate(raw)  # refuses anything the tailoring could not read
        path = career_path(settings)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            path.with_suffix(".previous.json").write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        path.write_text(json.dumps(parsed.model_dump(), indent=1, ensure_ascii=False), encoding="utf-8")

    def _career_raw() -> dict:
        path = career_path(settings)
        try:
            return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        except ValueError:
            raise HTTPException(status_code=409, detail="career_profile.json cannot be read; fix it on My info first")

    def _role_fields(t: dict, body: plans.RoleTypeIn) -> None:
        from ..resume.instructions import THEMES

        clean = lambda xs: [x.strip()[:80] for x in xs if isinstance(x, str) and x.strip()]  # noqa: E731
        if body.name is not None:
            if not body.name.strip():
                raise HTTPException(status_code=422, detail="a role type needs a name")
            t["name"] = body.name.strip()
        if body.keywords is not None:
            t["role_terms"] = [k.lower() for k in clean(body.keywords)]
        if body.lead_with is not None:
            t["evidence"] = clean(body.lead_with)
        if body.emphasize is not None:
            bad = [e for e in body.emphasize if e not in THEMES]
            if bad:
                raise HTTPException(status_code=422, detail=f"unknown theme: {', '.join(bad)}")
            t["emphasize"] = list(dict.fromkeys(body.emphasize))

    def _save_goals(tid: str, body: plans.RoleTypeIn) -> None:
        goals = plans.load_track_goals(settings.data_dir)
        g = goals.setdefault(tid, {"resume_goal": "", "cover_goal": ""})
        for k in ("resume_goal", "cover_goal"):
            if getattr(body, k) is not None:
                g[k] = plans.clean_goal(getattr(body, k))
        plans.save_track_goals(settings.data_dir, goals)

    @app.post("/api/desk/tracks", dependencies=auth)
    def add_track(body: plans.RoleTypeIn) -> dict:
        """A new role type the person pursues: its name, the title words that mark it, what to lead with, and detailed
        resume and cover-letter instructions for every job of this type."""
        if not (body.name or "").strip():
            raise HTTPException(status_code=422, detail="a role type needs a name")
        raw = _career_raw()
        tracks = raw.setdefault("tracks", [])
        t = {"id": plans.slug(body.name, {x.get("id") for x in tracks}), "name": "", "kind": "adjacent",
             "priority": len(tracks) + 1, "custom": True}
        _role_fields(t, body)
        tracks.append(t)
        _save_career_raw(raw)
        _save_goals(t["id"], body)
        return next(x for x in list_tracks() if x["id"] == t["id"])

    @app.patch("/api/desk/tracks/{tid}", dependencies=auth)
    def edit_track(tid: str, body: plans.RoleTypeIn) -> dict:
        raw = _career_raw()
        t = next((x for x in raw.get("tracks", []) if x.get("id") == tid), None)
        if t is None:
            raise HTTPException(status_code=404, detail="no such role type")
        _role_fields(t, body)
        _save_career_raw(raw)
        _save_goals(tid, body)
        return next(x for x in list_tracks() if x["id"] == tid)

    @app.delete("/api/desk/tracks/{tid}", dependencies=auth)
    def delete_track(tid: str) -> dict:
        """Only a role type made on the Desk; jobs set to it go back to the type their posting reads as."""
        raw = _career_raw()
        t = next((x for x in raw.get("tracks", []) if x.get("id") == tid), None)
        if t is None:
            raise HTTPException(status_code=404, detail="no such role type")
        if not t.get("custom"):
            raise HTTPException(status_code=409, detail="this role type comes from your career profile; edit it on My info")
        raw["tracks"] = [x for x in raw["tracks"] if x.get("id") != tid]
        _save_career_raw(raw)
        goals = plans.load_track_goals(settings.data_dir)
        goals.pop(tid, None)
        plans.save_track_goals(settings.data_dir, goals)
        with store.lock:
            items = store.load()
            for p in items:
                if p.get("track") == tid:
                    p["track"] = ""
            store.save(items)
        return {"deleted": tid}

    @app.get("/api/desk/upcoming", dependencies=auth)
    def get_upcoming(days: int = 21) -> list[dict]:
        """Deadlines, follow-ups and interviews in the next `days` days, and anything overdue."""
        return plans.upcoming(store.load(), days=max(1, min(days, 365)))

    @app.post("/api/desk/postings", dependencies=auth)
    def add_posting(req: AddRequest) -> dict:
        url, text, title, site = req.url.strip(), req.text, req.title, ""
        if url:
            with store.lock:
                for p in store.load():
                    if p.get("url") == url:
                        return dict(_summary(p), duplicate=True)
        if not text:
            if not url:
                raise HTTPException(status_code=422, detail="give a link or the posting text")
            url = _public_http_url(url)
            with browser_lock:
                try:
                    got = fetch_posting(url, settings)
                except HTTPException:
                    raise
                except Exception as e:
                    raise HTTPException(status_code=502, detail=f"could not open the link ({type(e).__name__})")
            text, title, site = got.get("text", ""), title or got.get("title", ""), got.get("site", "")
        if blocked_page(text, title):
            raise HTTPException(status_code=422, detail="the site stopped the reader: open the posting in Chrome and "
                                                        "save it with Tailor Assist, or paste its text")
        if len(text.strip()) < 200:
            raise HTTPException(status_code=422, detail="no posting text found there")
        source = req.source if req.source in {"link", "extension", "text"} else "link"
        gh = greenhouse_meta(url) or workable_meta(url)
        if re.fullmatch(r"(?i)\s*(?:basic qualifications|single position|apply|description|job details?|careers?)\s*", title or ""):
            title = _title_from_text(text)  # a section heading read as the title (Amazon, Microsoft, 2026-11-24)
        if len(gh.get("text", "")) >= 500 and source != "text":  # the board's own copy of the posting, without the page around it
            text = gh["text"]
        return add_posting_record(store, text, url=url, title=req.title or gh.get("title") or clean_board_title(title),
                                  company=gh.get("company") or company_from(url, site, text), source=source)

    @app.post("/api/desk/postings/pdf", dependencies=auth)
    def add_pdfs(files: list[UploadFile] = File(...)) -> list[dict]:
        added = []
        for f in files[:20]:
            name = Path(f.filename or "posting.pdf").name
            if not name.lower().endswith((".pdf", ".txt")):
                raise HTTPException(status_code=422, detail=f"{name}: use a PDF (or .txt)")
            data = f.file.read(15 * 1024 * 1024 + 1)
            if len(data) > 15 * 1024 * 1024:
                raise HTTPException(status_code=413, detail=f"{name} is over 15 MB")
            with tempfile.TemporaryDirectory() as d:
                path = Path(d) / name
                path.write_bytes(data)
                try:
                    text = load_job_text(path)
                except Exception as e:
                    raise HTTPException(status_code=422, detail=f"{name}: could not read it ({type(e).__name__})")
            if len(text.strip()) < 200:
                raise HTTPException(status_code=422, detail=f"{name}: no text found (a scanned image?)")
            added.append(_new(text, source="pdf", file=name, company=company_from_file(name, text)))
        with store.lock:
            items = store.load()
            items[:0] = added
            store.save(items)
        return [_summary(p) for p in added]

    @app.patch("/api/desk/postings/{pid}", dependencies=auth)
    def patch_posting(pid: str, req: PatchRequest) -> dict:
        with store.lock:
            items = store.load()
            p = store.find(items, pid)
            if req.stage is not None:
                if req.stage not in STAGES:
                    raise HTTPException(status_code=422, detail=f"stage must be one of {', '.join(STAGES)}")
                if req.stage == "applied" and p.get("stage") != "applied":
                    p["applied_at"] = datetime.now().isoformat(timespec="seconds")
                    plans.on_applied(p)
                elif req.stage != p.get("stage"):
                    plans.log_event(p, f"stage: {req.stage}")
                p["stage"] = req.stage
            if req.outcome is not None:
                if req.outcome not in OUTCOMES:
                    raise HTTPException(status_code=422, detail=f"outcome must be one of {', '.join(o or 'blank' for o in OUTCOMES)}")
                if req.outcome != p.get("outcome", ""):
                    plans.log_event(p, f"outcome: {req.outcome or 'none yet'}")
                p["outcome"] = req.outcome
            for k in ("title", "company", "notes", "letter"):
                if getattr(req, k) is not None:
                    p[k] = getattr(req, k).strip()
            _apply_plan(p, req)
            store.save(items)
            if req.stage is not None:
                _update_tracker(items)
        return _planned(p)

    career_cache: dict = {}

    def _career():
        """The career profile, read again only when its file changes (the Desk lists every posting at once)."""
        path = career_path(settings)
        stamp = path.stat().st_mtime if path.exists() else 0
        if career_cache.get("stamp") != stamp:
            try:
                career_cache.update(stamp=stamp, career=load_career(settings), roles={})
            except Exception:
                career_cache.update(stamp=stamp, career=None, roles={})
        return career_cache["career"]

    def _role_type(p: dict, career) -> dict:
        """plans.role_type, remembered per posting: reading every posting's text on each listing took 17 s (165 jobs)."""
        if p.get("track"):
            return plans.role_type(p, career)
        key = (p["id"], p.get("title", ""), len(p.get("text") or ""))
        roles = career_cache.setdefault("roles", {})
        if key not in roles:
            roles[key] = plans.role_type(p, career)
        return roles[key]

    def _apply_plan(p: dict, req: PatchRequest) -> None:
        """The job's plan from a PATCH: refused whole if a value is wrong (an unknown role type, a date that is not one)."""
        if req.track is not None:
            ids = {t.id for t in plans.tracks_of(_career())}
            if req.track and req.track not in ids:
                raise HTTPException(status_code=422, detail=f"role type must be one of {', '.join(sorted(ids)) or 'none (no career tracks)'}, or blank")
            if req.track != p.get("track", ""):
                plans.log_event(p, f"role type: {req.track or 'from the posting'}")
            p["track"] = req.track
        for kind in ("resume_goal", "cover_goal"):
            val = getattr(req, kind)
            if val is not None:
                val = plans.clean_goal(val)
                if val != p.get(kind, ""):
                    plans.log_event(p, f"{kind.replace('_', ' ')} {'set' if val else 'cleared'}")
                p[kind] = val
        d = p.setdefault("dates", {})
        try:
            for kind in ("deadline", "follow_up"):
                val = getattr(req, kind)
                if val is not None:
                    d[kind] = plans.iso_day(val, kind.replace("_", "-"))
            if req.interviews is not None:
                ivs = [dict(iv.model_dump(), date=plans.iso_day(iv.date, "interview date")) for iv in req.interviews]
                if len(ivs) > len(d.get("interviews") or []):
                    plans.log_event(p, "interview added")
                d["interviews"] = sorted(ivs, key=lambda iv: (iv["date"], iv.get("time", "")))
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))

    def _planned(p: dict, career=None, track_goals: dict | None = None) -> dict:
        """A posting with its role type and the goals tailoring follows (for the Desk and the API)."""
        out = _summary(p)
        career = career if career is not None else _career()
        g = plans.goals_for(p, career, track_goals if track_goals is not None else plans.load_track_goals(settings.data_dir),
                            role=_role_type(p, career))
        out["role_type"] = g["role_type"]
        out["goals"] = {k: g[k] for k in ("resume", "resume_from", "cover", "cover_from")}
        return out

    overrides_path = settings.profile_dir / "profile_overrides.json"

    def _update_tracker(items: list[dict]) -> None:
        try:
            write_tracker(settings, items)
        except Exception as e:  # e.g. the sheet is open in Excel on Windows: the next change writes it again
            print(f"desk: could not update the tracker ({type(e).__name__})", flush=True)

    @app.get("/api/desk/extension.zip", dependencies=auth)
    def extension_zip() -> Response:
        """The Tailor Assist extension as a zip, to load in Chrome on this or another computer (Load unpacked). Only the
        extension's own files: the access token is never in them (it is pasted into the Options page)."""
        folder = EXTENSION_DIR
        if not (folder / "manifest.json").exists():
            raise HTTPException(status_code=404, detail="the extension folder is missing")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for f in sorted(folder.rglob("*")):
                if f.is_file() and not f.name.startswith(".") and "__pycache__" not in f.parts:
                    z.write(f, Path("TailorAssist") / f.relative_to(folder))
        return Response(buf.getvalue(), media_type="application/zip",
                        headers={"Content-Disposition": 'attachment; filename="TailorAssist_extension.zip"'})

    @app.get("/api/desk/tracker", dependencies=auth)
    def tracker() -> FileResponse:
        path = write_tracker(settings, store.load())
        return FileResponse(path, filename=TRACKER_NAME,
                            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    @app.get("/api/desk/career", dependencies=auth)
    def get_career() -> dict:
        """The person's permanent career context, as they edit it on My info."""
        path = career_path(settings)
        return {"text": path.read_text(encoding="utf-8") if path.exists() else ""}

    @app.put("/api/desk/career", dependencies=auth)
    def put_career(body: CareerText) -> dict:
        try:
            parsed = CareerProfile.model_validate(json.loads(body.text))
        except ValueError as e:
            raise HTTPException(status_code=422, detail=f"Not saved: {str(e)[:300]}")
        path = career_path(settings)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            path.with_suffix(".previous.json").write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        path.write_text(json.dumps(parsed.model_dump(), indent=1, ensure_ascii=False), encoding="utf-8")
        return {"saved": True, "tracks": len(parsed.tracks)}

    @app.get("/api/desk/me", dependencies=auth)
    def get_me() -> dict:
        """What forms get filled with: from the resume (read-only here) and what the person entered on My info."""
        extras = (json.loads(overrides_path.read_text(encoding="utf-8")).get("extras", {})
                  if overrides_path.exists() else {})
        base = {}
        if profile is not None:
            base = {"name": profile.full_name, "email": profile.email, "phone": profile.phone,
                    "linkedin": profile.linkedin_url or "", "portfolio": profile.portfolio_url or ""}
        return {"from_resume": base, "mine": {k: extras.get(k) or "" for k in MY_INFO}}

    @app.put("/api/desk/me", dependencies=auth)
    def put_me(body: MyInfo) -> dict:
        data = json.loads(overrides_path.read_text(encoding="utf-8")) if overrides_path.exists() else {}
        extras = data.get("extras", {})
        for k in MY_INFO:
            v = getattr(body, k).strip()
            if v:
                extras[k] = v
            else:
                extras.pop(k, None)
            if profile is not None:
                setattr(profile, k, v or None)  # the next Fill uses it: no restart
        data["extras"] = extras
        overrides_path.parent.mkdir(parents=True, exist_ok=True)
        overrides_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        return get_me()

    # One-click Apply: the Desk opens the posting with a one-time code in the link; the extension fills the form only if
    # the server confirms that code (used once, within two minutes). A web page cannot make it fill by itself.
    open_codes: dict[str, tuple[str, float]] = {}

    def apply_url(p: dict) -> str:
        url = p.get("url") or ""
        u = urlparse(url)
        if u.hostname == "jobs.lever.co" and not u.path.rstrip("/").endswith("/apply"):
            url = url.split("?")[0].rstrip("/") + "/apply"  # Lever's form is on its own page
        elif u.hostname == "jobs.ashbyhq.com" and not u.path.rstrip("/").endswith("/application"):
            url = url.split("?")[0].rstrip("/") + "/application"  # Ashby's too (Uncountable, 2026-11-03: Overview opened)
        elif (u.hostname or "").endswith(".applytojobs.ca") and re.fullmatch(r"/[\w-]+/\d+/?", u.path):
            url = url.split("?")[0].rstrip("/") + "/apply"  # this board's form is on its own page (Carpedia, 2026-11-22)
        elif (u.hostname or "").endswith((".myworkdayjobs.com", ".myworkdaysite.com")) and "/job/" in u.path and "/apply" not in u.path:
            url = url.split("?")[0].rstrip("/") + "/apply/applyManually"  # Workday: past its "how do you want to apply?"
        if (form := greenhouse_form(url, settings, p.get("company") or "")):
            url = form
        elif (form := greenhouse_own_form(url)):
            url = form
        return url.split("#")[0]

    @app.post("/api/desk/postings/{pid}/open", dependencies=auth)
    def open_posting(pid: str) -> dict:
        p = store.find(store.load(), pid)
        if not p.get("url"):
            raise HTTPException(status_code=422, detail="this posting has no link (it came from a PDF)")
        now = time.time()
        for k in [k for k, (_, t) in open_codes.items() if now - t > 120]:
            del open_codes[k]
        code = secrets.token_urlsafe(12)
        open_codes[code] = (pid, now)
        with store.lock:
            items = store.load()
            q = store.find(items, pid)
            if q.get("stage") == "saved":
                q["stage"] = "applying"
                store.save(items)
        return {"url": f"{apply_url(p)}#tailor-fill={code}"}

    # ---- the apply queue (2026-10-13, the person: "get project tailor to apply automatically for me"): postings are
    # opened one after another; each is filled step by step up to Submit, the person submits it, and the extension asks
    # for the next one. Nothing here submits anything.
    queue_path = settings.data_dir / "desk" / "apply_queue.json"

    def _load_queue() -> list[str]:
        try:
            return [str(x) for x in json.loads(queue_path.read_text(encoding="utf-8"))]
        except (OSError, ValueError):
            return []

    def _save_queue(ids: list[str]) -> None:
        queue_path.parent.mkdir(parents=True, exist_ok=True)
        queue_path.write_text(json.dumps(ids), encoding="utf-8")

    def _queueable(p: dict) -> bool:
        url = p.get("url") or ""
        return bool(url) and p.get("stage") not in ("applied", "skipped") and "12twenty.com" not in url

    @app.post("/api/desk/queue", dependencies=auth)
    def set_queue(body: dict) -> dict:
        items = {p["id"]: p for p in store.load()}
        ids = [str(i) for i in (body.get("ids") or []) if str(i) in items and _queueable(items[str(i)])][:100]
        _save_queue(ids)
        return {"ids": ids, "left": len(ids)}

    @app.get("/api/desk/queue", dependencies=auth)
    def get_queue() -> dict:
        ids = _load_queue()
        return {"ids": ids, "left": len(ids)}

    @app.post("/api/desk/queue/next", dependencies=auth)
    def queue_next() -> dict:
        """The next posting to apply to, opened by the extension after the person submits the one before."""
        ids = _load_queue()
        items = {p["id"]: p for p in store.load()}
        while ids:
            pid = ids.pop(0)
            p = items.get(pid)
            if not p or not _queueable(p):
                continue
            _save_queue(ids)
            opened = open_posting(pid)
            return {"done": False, "id": pid, "url": opened["url"], "title": p.get("title", ""),
                    "company": p.get("company", ""), "left": len(ids)}
        _save_queue([])
        return {"done": True, "left": 0}

    @app.post("/api/desk/autofill/{code}", dependencies=auth)
    def autofill_ok(code: str) -> dict:
        hit = open_codes.pop(code, None)  # once only
        if not (hit and time.time() - hit[1] <= 120):
            return {"ok": False}
        p = store.find(store.load(), hit[0])
        # the posting goes along: a form-only page (Greenhouse's direct form) has no job description to tailor to
        return {"ok": True, "posting": {"title": p.get("title", ""), "url": p.get("url", ""),
                                        "text": (p.get("text") or "")[:40000]}}

    @app.post("/api/desk/applied", dependencies=auth)
    def mark_applied(req: AppliedRequest) -> dict:
        """The extension saw a "thank you for applying" page: mark the matching posting applied (never un-applies)."""
        from ..fill.answers import add_to_library

        with store.lock:
            items = store.load()
            p = match_applied(items, req.url, req.title, req.page_text)
            if not p and len(req.posting_text.strip()) >= 300:
                # a role applied to without saving it first: remembered from its posting page (the person, 2026-10-30:
                # "every time we apply, have Project Tailor remember the roles automatically")
                p = _new(req.posting_text, url=req.posting_url or req.url, title=req.posting_title, source="applied")
                items.insert(0, p)
            kept = add_to_library(settings.profile_dir / "answer_library.json", req.answers,
                                  company=(p or {}).get("company", ""), title=(p or {}).get("title", "")) if req.answers else 0
            if kept:
                print(f"desk: kept {kept} answer(s) in the answer library", flush=True)
            if not p:
                return {"matched": None, "kept_answers": kept}
            already = p.get("stage") == "applied"
            p["stage"] = "applied"
            p.setdefault("applied_at", datetime.now().isoformat(timespec="seconds"))
            if not already:
                plans.on_applied(p)
            if req.resume_id or "sent_resume" not in p:
                # the version the form actually got, and its keyword match (the tracker's Resume column)
                p["sent_resume"] = req.resume_id
                rep_path = settings.output_dir / "tailored" / f"{req.resume_id}.json"
                try:
                    p["sent_ats"] = json.loads(rep_path.read_text(encoding="utf-8")).get("ats_after") if req.resume_id else None
                except (OSError, ValueError):
                    p["sent_ats"] = None
            store.save(items)
            _update_tracker(items)
        print(f"desk: marked applied {p['id']} ({'already' if already else 'new'})", flush=True)
        return {"matched": p["id"], "title": p["title"], "company": p.get("company", ""), "already": already,
                "kept_answers": kept}

    @app.post("/api/desk/applied-list", dependencies=auth)
    def mark_listed_applied(req: AppliedListRequest) -> dict:
        """Workday's Candidate Home lists the applications sent on that site: the Desk's roles among them are applied."""
        with store.lock:
            items = store.load()
            hits = listed_as_applied(items, req.url, req.page_text)
            for p in hits:
                p["stage"] = "applied"
                p.setdefault("applied_at", datetime.now().isoformat(timespec="seconds"))
                plans.on_applied(p)
            if hits:
                store.save(items)
                _update_tracker(items)
        for p in hits:
            print(f"desk: marked applied {p['id']} (listed on the site's candidate home)", flush=True)
        return {"marked": [{"id": p["id"], "title": p["title"], "company": p.get("company", "")} for p in hits]}

    @app.delete("/api/desk/postings/{pid}", dependencies=auth)
    def delete_posting(pid: str) -> dict:
        with store.lock:
            items = store.load()
            store.find(items, pid)
            store.save([p for p in items if p["id"] != pid])
        return {"deleted": pid}

    from .search_routes import register_search  # the role search saves into this Desk

    register_search(app, settings, auth, store, run_tailor, browser_lock)

    from .network_routes import register_network  # people to ask for referrals, per posting

    register_network(app, settings, auth, store, profile, token)

    @app.post("/api/desk/postings/{pid}/tailor", dependencies=auth)
    def tailor_posting(pid: str, ask: TailorAsk) -> dict:
        p = store.find(store.load(), pid)
        goals = plans.goals_for(p, _career(), plans.load_track_goals(settings.data_dir))
        tailor_desk_posting(store, run_tailor, pid, ask.instruction, goals)
        return _planned(store.find(store.load(), pid))
