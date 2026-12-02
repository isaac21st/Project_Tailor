"""Training data for the keyword-wording fine-tune, made by the local model itself and kept only when check_weave passes.

Steps (each resumable; output in <data_dir>/finetune/data):
  bullets  - the local model writes generic resume bullets (many fields, made-up people) that carry the evidence of
             each keyword. Bullets close to the person's own resume are dropped, so their resume stays a clean test set.
  sample   - for every (bullet, keyword) pair the evidence rules allow, the model is asked with the production prompt
             (wordings._prompt / SYSTEM) a few times; every option is judged by check_weave.
  split    - chat-format train.jsonl / valid.jsonl for mlx_lm.lora: the answer is up to 3 passing options, best first.

No Claude output goes into the data: the teacher is the model being trained, filtered by the project's own checker.

  python scripts/finetune/make_data.py bullets|sample|split [--model qwen3:8b] [--url http://localhost:11434/v1]
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tailor.config import DEFAULT_DATA_DIR  # noqa: E402
from tailor.llm.clients import HttpChatClient  # noqa: E402
from tailor.resume import wordings as W  # noqa: E402
from tailor.resume.keywords import VOCAB  # noqa: E402

OUT = DEFAULT_DATA_DIR / "finetune" / "data"

# plain phrases that carry each keyword's evidence (keywords.VOCAB evidence patterns, said as a resume would)
HINTS = {
    "Data analysis": ["analyzed data from", "analyzed 2,400 customer records", "a dataset of", "data analytics"],
    "Data visualization": ["Tableau", "Power BI", "Matplotlib charts", "visualizations"],
    "Dashboards": ["a dashboard", "interactive views"],
    "Quantitative analysis": ["analyzed 1,200 survey responses", "a 14% over the prior year", "data analytics"],
    "Qualitative research": ["interviews and synthesized", "synthesized findings"],
    "User research": ["user interviews", "usability testing", "virtual interviews", "UX research"],
    "Usability testing": ["usability testing"],
    "User interviews": ["interviews with"],
    "Prototyping": ["prototyped", "prototypes", "wireframing"],
    "Wireframing": ["wireframes", "wireframed"],
    "Personas": ["personas"],
    "Information architecture": ["information architecture"],
    "Survey design": ["a survey of", "surveys"],
    "Research synthesis": ["synthesized", "synthesizing"],
    "Market research": ["market research", "national benchmarks", "industry trends"],
    "Competitive analysis": ["competitive analysis"],
    "Primary research": ["expert interviews", "user interviews", "virtual interviews"],
    "Secondary research": ["reviewed 60 research articles", "a literature review"],
    "Benchmarking": ["benchmarks", "benchmarked against"],
    "Trend analysis": ["trend analysis", "industry trends"],
    "Product strategy": ["product strategy", "owned strategy and execution", "brand strategy"],
    "Conversion optimization": ["lifting checkout conversion", "raising conversion 12%"],
    "Onboarding design": ["the onboarding flow", "simplified onboarding"],
    "Brand strategy": ["a brand system", "brand strategy"],
    "Customer segmentation": ["segmentation"],
    "Customer insights": ["customer behavior", "customer needs", "user needs"],
    "Operating-model design": ["an operating-model"],
    "Process improvement": ["operational bottlenecks", "cross-functional improvements"],
    "Facility planning": ["floor-by-floor layouts", "a planning framework for a 40,000-square-foot"],
    "Project management": ["led the pricing workstream", "owned strategy and execution end-to-end"],
    "Strategic recommendations": ["recommendations"],
    "Stakeholder communication": ["stakeholders"],
    "Cross-functional collaboration": ["cross-functional"],
    "Customer experience": ["net promoter score", "customer needs"],
    "Healthcare operations": ["a care center", "an operating-model and planning framework"],
    "Data cleaning": ["a data-cleanup", "a standardized dataset", "validating every output"],
    "CRM": ["HubSpot", "Salesforce", "GoHighLevel"],
    "Generative AI": ["ChatGPT", "Claude", "Gemini", "AI-assisted", "an LLM"],
    "Healthcare": ["a health system", "a care center", "clinical teams"],
    "Fintech": ["a fintech startup", "an investor platform"],
}
FIELDS = ["management consulting", "product management", "UX design", "hospital operations", "retail analytics",
          "nonprofit programs", "marketing", "fintech startup", "public health research", "supply chain",
          "university lab", "e-commerce", "SaaS customer success", "real estate", "manufacturing", "education nonprofit"]

BULLET_SYS = ("You write realistic resume bullets for made-up people. Past tense, start with a strong verb, one sentence, "
              "12 to 28 words, concrete numbers where natural, no period at the end. Reply with JSON only.")


def client(args) -> HttpChatClient:
    return HttpChatClient(args.url, args.model, timeout_s=300)


def own_bullets() -> list[str]:
    try:
        base = json.loads((DEFAULT_DATA_DIR / "profile" / "base_resume.json").read_text(encoding="utf-8"))
    except OSError:
        return []
    out = []
    def walk(x):
        if isinstance(x, dict):
            for k, v in x.items():
                if k == "bullets" and isinstance(v, list):
                    out.extend(b for b in v if isinstance(b, str))
                else:
                    walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    walk(base)
    return out


def _words(t: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]{4,}", t.lower())}


def too_close(b: str, mine: list[set[str]]) -> bool:
    wb = _words(b)
    return any(len(wb & m) / max(1, min(len(wb), len(m))) > 0.5 for m in mine)


def step_bullets(args) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / "bullets.jsonl"
    have = [json.loads(l) for l in path.open()] if path.exists() else []
    done = {(h["term"], h["round"]) for h in have}
    mine = [_words(b) for b in own_bullets()]
    seen = {h["text"] for h in have}
    c, rnd = client(args), random.Random(7)
    with path.open("a") as f:
        for r in range(args.rounds):
            for term, hints in HINTS.items():
                if (term, r) in done:
                    continue
                fields = rnd.sample(FIELDS, 4)
                bold = " Put **double asterisks** around tool or method names in two of them." if r % 2 else ""
                prompt = (f"Write 8 different resume bullets. Spread them across these fields: {', '.join(fields)}. "
                          f"Each bullet must contain one of these phrases, worded naturally: {'; '.join(hints)}. "
                          f"Do not use the words '{term.lower()}' themselves.{bold} "
                          'Reply as {"bullets": ["...", ...]}')
                try:
                    raw = c.complete(prompt, system=BULLET_SYS, json_mode=True, max_tokens=900, temperature=0.9)
                    got = json.loads(raw).get("bullets", [])
                except Exception as e:
                    print("skip", term, type(e).__name__)
                    continue
                kept = 0
                for b in got if isinstance(got, list) else []:
                    b = re.sub(r"\s+", " ", str(b)).strip().lstrip("-• ").rstrip(".")
                    if len(b) < 40 or b in seen or too_close(b, mine):
                        continue
                    seen.add(b)
                    f.write(json.dumps({"term": term, "round": r, "text": b}, ensure_ascii=False) + "\n")
                    kept += 1
                if not kept:  # remember the empty round so a restart does not repeat it
                    f.write(json.dumps({"term": term, "round": r, "text": ""}) + "\n")
                f.flush()
                print(f"round {r} {term}: {kept} bullets")


def pairs_for(text: str) -> list:
    plain = text.replace("*", "")
    out = []
    for t in VOCAB:
        ev = t.ev()
        if ev is None or t.name in W.NOT_WOVEN or not ev.search(plain) or t.on_resume().search(plain):
            continue
        out.append(t)
    return out


def step_sample(args) -> None:
    bullets = [json.loads(l)["text"] for l in (OUT / "bullets.jsonl").open()]
    bullets = list(dict.fromkeys(b for b in bullets if b))
    pairs = [(b, t) for b in bullets for t in pairs_for(b)]
    rnd = random.Random(11)
    rnd.shuffle(pairs)
    per_term: dict[str, int] = {}
    chosen = []
    for b, t in pairs:  # balance: no keyword takes over the set
        if per_term.get(t.name, 0) < args.per_term:
            per_term[t.name] = per_term.get(t.name, 0) + 1
            chosen.append((b, t))
    path = OUT / f"samples_{args.tag}.jsonl"
    done = {(json.loads(l)["source"], json.loads(l)["term"]) for l in path.open()} if path.exists() else set()
    todo = [(b, t) for b, t in chosen if (b, t.name) not in done]
    print(f"{len(pairs)} pairs, {len(chosen)} chosen, {len(todo)} to sample")
    c, t0 = client(args), time.time()
    with path.open("a") as f:
        for i, (b, t) in enumerate(todo, 1):
            cands = []
            for temp in args.temps:
                try:
                    raw = c.complete(W._prompt(b, t), system=W.SYSTEM, json_mode=True, max_tokens=600, temperature=temp)
                    opts = json.loads(raw).get("options", [])
                except Exception as e:
                    cands.append({"text": "", "why": f"model: {type(e).__name__}"})
                    continue
                for o in opts if isinstance(opts, list) else []:
                    text, why = W.check_weave(b, str(o), t)
                    cands.append({"text": text, "why": why})
            f.write(json.dumps({"source": b, "term": t.name, "cands": cands}, ensure_ascii=False) + "\n")
            f.flush()
            ok = sum(x["why"] is None for x in cands)
            el = time.time() - t0
            print(f"{i}/{len(todo)} {t.name}: {ok}/{len(cands)} pass  ({el / i:.1f}s each)", flush=True)


# ---- style filter for training answers only (production check_weave is unchanged). Two patterns the checker lets
# through and a careful writer would not: the keyword as a label in front of a noun ("a healthcare operations member",
# "a facility planning operating-model"), and the keyword repeating a word the sentence already has ("through customer
# insights by applying segmentation insights", "data cleaning to reframe a data-cleanup request").
FOLLOW = set("""to through with on of for in across by and or from into using that which while as at via among based
including when where""".split())
GENERIC_HEAD = {"research"}  # "secondary research" next to "research articles" is fine


def style_problem(text: str, term_name: str) -> str | None:
    t = W._term(term_name)
    plain = text.replace("*", "")
    m = t.on_resume().search(plain) if t else None
    if not m:
        return "no keyword"
    end = m.end() + len(re.match(r"[A-Za-z]*", plain[m.end():]).group(0))  # to the end of the word ("prototyp|ing")
    # the rest of a keyword whose pattern matches only its first word ("quantitative| analysis")
    name_words = t.name.lower().replace("-", " ").split()
    matched = re.findall(r"[a-z]+", plain[m.start():end].lower())
    for w in name_words[len(matched):]:
        nxt_w = re.match(r"[\s-]+(" + re.escape(w[:5]) + r"[a-z]*)", plain[end:], re.I)
        if not nxt_w:
            break
        end += nxt_w.end()
    after = plain[end:]
    nxt = re.match(r"\s*([A-Za-z][A-Za-z-]*)", after)
    if nxt and not re.match(r"\s*[,;:()]", after) and nxt.group(1).lower() not in FOLLOW:
        return f"keyword used as a label before '{nxt.group(1)}'"
    head = re.findall(r"[A-Za-z]+", plain[m.start():end])[-1].lower()
    if head not in GENERIC_HEAD and len(head) >= 4:
        rest = (plain[:m.start()] + " " + plain[end:]).lower()
        if any(W._stem(w) == W._stem(head) for w in re.findall(r"[a-z]+", rest)):
            return f"repeats '{head}'"
    return None


def step_split(args) -> None:
    rows = []
    for p in sorted(OUT.glob("samples_*.jsonl")):
        rows += [json.loads(l) for l in p.open()]
    by_pair: dict[tuple, dict] = {}
    for r in rows:
        k = (r["source"], r["term"])
        by_pair.setdefault(k, {"source": r["source"], "term": r["term"], "cands": []})["cands"] += r["cands"]
    examples = []
    for k, r in by_pair.items():
        term = W._term(r["term"])
        good = list(dict.fromkeys(c["text"] for c in r["cands"] if c["why"] is None
                                  and (args.no_style or style_problem(c["text"], r["term"]) is None)))
        if not good or term is None:
            continue
        good.sort(key=lambda x: -W._rank(r["source"], x))
        answer = json.dumps({"options": good[:3]}, ensure_ascii=False)
        examples.append({"source": r["source"], "messages": [
            {"role": "system", "content": W.SYSTEM},
            {"role": "user", "content": W._prompt(r["source"], term)},
            {"role": "assistant", "content": answer}]})
    # split by bullet, so validation bullets are never seen in training
    srcs = sorted({e["source"] for e in examples})
    random.Random(3).shuffle(srcs)
    val_src = set(srcs[: max(1, len(srcs) // 10)])
    train = [e for e in examples if e["source"] not in val_src]
    valid = [e for e in examples if e["source"] in val_src]
    for name, part in (("train", train), ("valid", valid)):
        with (OUT / f"{name}.jsonl").open("w") as f:
            for e in part:
                f.write(json.dumps({"messages": e["messages"]}, ensure_ascii=False) + "\n")
    print(f"{len(by_pair)} pairs sampled, {len(examples)} with a passing wording: {len(train)} train, {len(valid)} valid")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("step", choices=["bullets", "sample", "split"])
    ap.add_argument("--model", default="qwen3:8b")
    ap.add_argument("--url", default="http://localhost:11434/v1")
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--per-term", type=int, default=25)
    ap.add_argument("--temps", type=float, nargs="+", default=[0.5, 0.8])
    ap.add_argument("--tag", default="base")
    ap.add_argument("--no-style", action="store_true")
    a = ap.parse_args()
    {"bullets": step_bullets, "sample": step_sample, "split": step_split}[a.step](a)
