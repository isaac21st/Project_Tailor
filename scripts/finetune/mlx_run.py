"""Batched Qwen3 on Apple MLX (base or base + LoRA adapter) for the keyword-wording fine-tune.

  sample - like make_data.py sample, but many prompts at once (about 5x faster than one Ollama call at a time)
  eval   - the production procedure (wordings.write_one: one call at temperature 0.5, a second at 0.7 if nothing
           passed) on a test set, scored by check_weave:
             --set mine  : the person's own (bullet, keyword) pairs from profile/ai_wordings.json (never trained on)
             --set valid : the held-out synthetic bullets (data/valid.jsonl)

Run with the finetune venv: ~/project_tailor_data/finetune/venv/bin/python scripts/finetune/mlx_run.py eval --set mine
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

from mlx_lm import load  # noqa: E402
from mlx_lm.generate import batch_generate  # noqa: E402
from mlx_lm.sample_utils import make_sampler  # noqa: E402

from tailor.config import DEFAULT_DATA_DIR  # noqa: E402
from tailor.resume import wordings as W  # noqa: E402

FT = DEFAULT_DATA_DIR / "finetune"
DATA = FT / "data"
MODEL = FT / "models" / "Qwen3-8B-4bit"


def parse_options(raw: str) -> list[str] | None:
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.S).strip()
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        return None
    try:
        opts = json.loads(m.group(0)).get("options", [])
    except ValueError:
        return None
    return [str(o) for o in opts] if isinstance(opts, list) else None


class Runner:
    def __init__(self, adapter: str | None, batch: int = 16):
        self.model, self.tok = load(str(MODEL), adapter_path=adapter)
        self.batch = batch

    def complete(self, items: list[tuple[str, str]], temp: float, max_tokens: int = 600, think: bool = False) -> list[str]:
        """items: (system, prompt). One reply each, generated together."""
        prompts = [self.tok.apply_chat_template([{"role": "system", "content": s}, {"role": "user", "content": p}],
                                                add_generation_prompt=True, enable_thinking=think)
                   for s, p in items]
        out: list[str] = []
        for i in range(0, len(prompts), 64):
            r = batch_generate(self.model, self.tok, prompts[i:i + 64], max_tokens=max_tokens,
                               sampler=make_sampler(temp=temp, top_p=0.95),
                               completion_batch_size=self.batch, prefill_batch_size=8)
            out += r.texts
        return out


def judge(source: str, term, opts: list[str] | None) -> list[dict]:
    if opts is None:
        return [{"text": "", "why": "model: bad JSON"}]
    res = []
    for o in opts:
        text, why = W.check_weave(source, o, term)
        res.append({"text": text, "why": why})
    return res


JUDGE_SYS = ("You are a strict resume editor. You compare an original resume bullet with a rewrite that adds a keyword. "
             "Reply with JSON only.")


def judge_prompt(source: str, rewrite: str, keyword: str) -> str:
    return (f"Original: {source}\nKeyword: {keyword}\nRewrite: {rewrite}\n\n"
            "Answer three questions about the rewrite:\n"
            "1. grammatical: is it a correct, well-formed English sentence (no broken clause, no word salad)?\n"
            "2. same_meaning: does it describe the same work with the same facts, without changing what was done "
            "or why (for example it must not say the keyword was used for something it was not)?\n"
            "3. natural: would a careful resume writer write it this way, with the keyword used correctly and no "
            "awkward or redundant phrase? Score 1 (clumsy) to 5 (reads as if written by hand).\n"
            'Reply as {"grammatical": true/false, "same_meaning": true/false, "natural": 1-5}')


CRITIC_SYS = ("You are a strict resume editor who catches clumsy keyword stuffing. Most keyword rewrites made by "
              "software are flawed; approve one only if you would put it on your own resume. Reply with JSON only.")


def critic_prompt(source: str, rewrite: str, keyword: str) -> str:
    return (f"Original: {source}\nKeyword: {keyword}\nRewrite: {rewrite}\n\n"
            "List every problem with the rewrite. Look for: a broken or ungrammatical clause; the keyword used as "
            "an adjective or label where it does not fit ('a supply chain budget template', 'a user research "
            "volunteer'); the keyword said to be the means of something it was not ('using dashboards to negotiate "
            "the contract'); redundancy (the keyword repeating what the sentence already says); a "
            "changed meaning; a lost detail. Then decide.\n"
            'Reply as {"problems": ["..."], "approve": true/false}')


def judge_many(run: "Runner", items: list[tuple[str, str, str]], mode: str = "critic") -> list[bool]:
    """(source, rewrite, keyword) -> good? Greedy, so the same input always gets the same verdict."""
    if mode == "critic":
        texts = run.complete([(CRITIC_SYS, critic_prompt(*it)) for it in items], 0.0, max_tokens=300)
    else:  # "think": Qwen3 reasons first, then answers the critic prompt
        texts = run.complete([(CRITIC_SYS, critic_prompt(*it)) for it in items], 0.0, max_tokens=1500, think=True)
    out = []
    for raw in texts:
        raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.S)
        m = re.search(r"\{.*\}", raw, re.S)
        try:
            d = json.loads(m.group(0)) if m else {}
        except ValueError:
            d = {}
        out.append(bool(d.get("approve")) and not d.get("problems"))
    return out


def _old_judge_many(run: "Runner", items: list[tuple[str, str, str]]) -> list[bool]:
    texts = run.complete([(JUDGE_SYS, judge_prompt(*it)) for it in items], 0.0, max_tokens=80)
    out = []
    for raw in texts:
        m = re.search(r"\{.*\}", raw, re.S)
        try:
            d = json.loads(m.group(0)) if m else {}
        except ValueError:
            d = {}
        out.append(bool(d.get("grammatical")) and bool(d.get("same_meaning")) and int(d.get("natural", 0) or 0) >= 4)
    return out


def cmd_judge(a) -> None:
    """Mark every passing candidate in data/samples_*.jsonl (or an eval file's best wordings) with the judge's verdict."""
    run = Runner(None, a.batch)  # the judge is always the base model
    if a.file:
        d = json.loads(Path(a.file).read_text())
        rows = [r for r in d["rows"] if r["best"]]
        ok = judge_many(run, [(r["source"], r["best"], r["term"]) for r in rows])
        for r, g in zip(rows, ok):
            r["judged_good"] = g
        n = len(d["rows"])
        d["summary"]["solved_and_good"] = round(sum(ok) / n, 3)
        Path(a.file).write_text(json.dumps(d, indent=1, ensure_ascii=False))
        print(a.file, "solved:", d["summary"]["solved"], "solved and judged good:", d["summary"]["solved_and_good"])
        return
    for p in sorted(DATA.glob("samples_*.jsonl")):
        rows = [json.loads(l) for l in p.open()]
        todo = [(i, j) for i, r in enumerate(rows) for j, c in enumerate(r["cands"])
                if c["why"] is None and "good" not in c]
        print(p.name, len(todo), "passing wordings to judge", flush=True)
        for s in range(0, len(todo), 256):
            part = todo[s:s + 256]
            ok = judge_many(run, [(rows[i]["source"], rows[i]["cands"][j]["text"], rows[i]["term"]) for i, j in part])
            for (i, j), g in zip(part, ok):
                rows[i]["cands"][j]["good"] = g
            with p.open("w") as f:
                for r in rows:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
            print(f"  {s + len(part)}/{len(todo)}: {sum(ok)}/{len(ok)} judged good", flush=True)


def cmd_bullets(a) -> None:
    import make_data as M

    path = DATA / "bullets.jsonl"
    have = [json.loads(l) for l in path.open()] if path.exists() else []
    seen = {h["text"] for h in have}
    mine = [M._words(b) for b in M.own_bullets()]
    rnd = random.Random(7 + len(have))
    jobs = []
    for r in range(a.rounds):
        for term, hints in M.HINTS.items():
            fields = rnd.sample(M.FIELDS, 4)
            bold = " Put **double asterisks** around tool or method names in two of them." if (r + len(term)) % 2 else ""
            jobs.append((term, f"Write 8 different resume bullets for 8 different made-up people. Their jobs are in "
                         f"{', '.join(fields)}, but do not name the field in the bullet. Each bullet must contain one "
                         f"of these phrases, worded naturally: {'; '.join(hints)}. Do not use the words "
                         f"'{term.lower()}' themselves.{bold} " + 'Reply as {"bullets": ["...", ...]}'))
    run = Runner(None, a.batch)
    t0 = time.time()
    texts = run.complete([(M.BULLET_SYS, p) for _, p in jobs], 0.9, max_tokens=900)
    kept = 0
    with path.open("a") as f:
        for (term, _), raw in zip(jobs, texts):
            m = re.search(r"\{.*\}", raw, re.S)
            try:
                got = json.loads(m.group(0)).get("bullets", []) if m else []
            except ValueError:
                got = []
            for b in got if isinstance(got, list) else []:
                b = re.sub(r"\s+", " ", str(b)).strip().lstrip("-• ").rstrip(".")
                if len(b) < 40 or b in seen or M.too_close(b, mine):
                    continue
                seen.add(b)
                kept += 1
                f.write(json.dumps({"term": term, "round": -1, "text": b}, ensure_ascii=False) + "\n")
    print(f"{kept} new bullets from {len(jobs)} prompts in {time.time() - t0:.0f}s")


def cmd_sample(a) -> None:
    from make_data import pairs_for  # same folder

    bullets = list(dict.fromkeys(json.loads(l)["text"] for l in (DATA / "bullets.jsonl").open() if json.loads(l)["text"]))
    pairs = [(b, t) for b in bullets for t in pairs_for(b)]
    rnd = random.Random(11)
    rnd.shuffle(pairs)
    per: dict[str, int] = {}
    chosen = []
    for b, t in pairs:
        if per.get(t.name, 0) < a.per_term:
            per[t.name] = per.get(t.name, 0) + 1
            chosen.append((b, t))
    if a.only_failed:  # expert iteration: only the pairs no earlier round solved
        solved = set()
        for p in DATA.glob("samples_*.jsonl"):
            for l in p.open():
                r = json.loads(l)
                if any(c["why"] is None for c in r["cands"]):
                    solved.add((r["source"], r["term"]))
        chosen = [(b, t) for b, t in chosen if (b, t.name) not in solved]
    path = DATA / f"samples_{a.tag}.jsonl"
    done = {(json.loads(l)["source"], json.loads(l)["term"]) for l in path.open()} if path.exists() else set()
    todo = [(b, t) for b, t in chosen if (b, t.name) not in done]
    print(f"{len(pairs)} pairs, {len(chosen)} chosen, {len(todo)} to sample", flush=True)
    run = Runner(a.adapter, a.batch)
    t0 = time.time()
    for i in range(0, len(todo), a.chunk):
        part = todo[i:i + a.chunk]
        cands = [[] for _ in part]
        for temp in a.temps:
            texts = run.complete([(W.SYSTEM, W._prompt(b, t)) for b, t in part], temp)
            for k, ((b, t), raw) in enumerate(zip(part, texts)):
                cands[k] += judge(b, t, parse_options(raw))
        with path.open("a") as f:
            for (b, t), c in zip(part, cands):
                f.write(json.dumps({"source": b, "term": t.name, "cands": c}, ensure_ascii=False) + "\n")
        ok = sum(any(x["why"] is None for x in c) for c in cands)
        n = i + len(part)
        print(f"{n}/{len(todo)}: {ok}/{len(part)} pairs solved in this chunk  "
              f"({(time.time() - t0) / n:.1f}s per pair)", flush=True)


def test_pairs(which: str) -> list[tuple[str, object]]:
    if which == "mine":
        items = json.loads((DEFAULT_DATA_DIR / "profile" / "ai_wordings.json").read_text())["items"]
        out = []
        for it in items:
            t = W._term(it["term"])
            if t is not None and W._still_evidenced(t, it["source"]):
                out.append((it["source"], t))
        return list(dict.fromkeys(out))
    out = []
    for l in (DATA / "valid.jsonl").open():
        m = json.loads(l)["messages"][1]["content"]
        src = re.search(r"Now this one\.\nBullet: (.*)\nKeyword: (.*)\n", m)
        t = next((x for x in W.VOCAB if x.name.lower() == src.group(2).lower()), None)
        out.append((src.group(1), t))
    return out


def cmd_eval(a) -> None:
    pairs = test_pairs(a.set)
    run = Runner(a.adapter, a.batch)
    rows = []
    t0 = time.time()
    for rep in range(a.reps):
        first = run.complete([(W.SYSTEM, W._prompt(b, t)) for b, t in pairs], 0.5)
        res = [judge(b, t, parse_options(r)) for (b, t), r in zip(pairs, first)]
        retry = [k for k, r in enumerate(res) if not any(x["why"] is None for x in r)]
        second = run.complete([(W.SYSTEM, W._prompt(*pairs[k])) for k in retry], 0.7) if retry else []
        res2 = {k: judge(*pairs[k], parse_options(r)) for k, r in zip(retry, second)}
        for k, (b, t) in enumerate(pairs):
            r1, r2 = res[k], res2.get(k, [])
            best = None
            for x in r1 + r2:
                if x["why"] is None and (best is None or W._rank(b, x["text"]) > W._rank(b, best)):
                    best = x["text"]
            rows.append({"rep": rep, "source": b, "term": t.name, "first_try": r1, "second_try": r2, "best": best})
    n = len(rows)
    solved = sum(r["best"] is not None for r in rows)
    solved1 = sum(any(x["why"] is None for x in r["first_try"]) for r in rows)
    opts = [x for r in rows for x in r["first_try"]]
    badjson = sum(x["why"] == "model: bad JSON" for x in opts)
    why: dict[str, int] = {}
    for x in opts:
        if x["why"] and x["why"] != "model: bad JSON":
            k = re.sub(r" '.*", "", x["why"])
            why[k] = why.get(k, 0) + 1
    summary = {"adapter": a.adapter or "base", "set": a.set, "pairs": len(pairs), "reps": a.reps,
               "solved": round(solved / n, 3), "solved_first_try": round(solved1 / n, 3),
               "option_pass_rate": round(sum(x["why"] is None for x in opts) / max(1, len(opts)), 3),
               "bad_json": badjson, "top_refusals": sorted(why.items(), key=lambda kv: -kv[1])[:6],
               "seconds": round(time.time() - t0)}
    print(json.dumps(summary, indent=1))
    (FT / "evals").mkdir(exist_ok=True)
    name = f"{a.set}_{Path(a.adapter).name if a.adapter else 'base'}"
    (FT / "evals" / f"{name}.json").write_text(json.dumps({"summary": summary, "rows": rows}, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["bullets", "sample", "eval", "judge"])
    ap.add_argument("--adapter", default=None)
    ap.add_argument("--batch", type=int, default=16)
    ap.add_argument("--per-term", type=int, default=25)
    ap.add_argument("--temps", type=float, nargs="+", default=[0.5, 0.8])
    ap.add_argument("--tag", default="base")
    ap.add_argument("--chunk", type=int, default=48)
    ap.add_argument("--only-failed", action="store_true")
    ap.add_argument("--set", default="mine", choices=["mine", "valid"])
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--file", default=None)
    a = ap.parse_args()
    sys.path.insert(0, str(Path(__file__).parent))
    {"bullets": cmd_bullets, "sample": cmd_sample, "eval": cmd_eval, "judge": cmd_judge}[a.cmd](a)
