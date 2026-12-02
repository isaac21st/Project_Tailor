"""Start your own profile from the examples:   python scripts/new_profile.py
                     or from your resume:      python scripts/new_profile.py --resume my_resume.pdf     (PDF, Word or text)

Copies examples/profile/* into <data_dir>/profile/ (default ~/project_tailor_data/profile), skipping any file you
already have, so it never overwrites your own. Then edit those copies: base_resume.json is your resume, the others
are your preferences (see PREFERENCES.md). Your data folder stays on your computer; it is not part of the project.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tailor.config import load_settings  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--resume", type=Path, help="read this resume into base_resume.json, in place of the example person")
    args = ap.parse_args()
    settings = load_settings()
    settings.ensure_dirs()
    src = ROOT / "examples" / "profile"
    dest = settings.profile_dir
    dest.mkdir(parents=True, exist_ok=True)
    if args.resume and not (dest / "base_resume.json").exists():
        from tailor.profile.import_resume import import_resume
        got = import_resume(args.resume)
        (dest / "base_resume.json").write_text(got.resume.model_dump_json(indent=2, exclude_none=True), encoding="utf-8")
        print(f"read your resume into {dest / 'base_resume.json'}. Every tailored version is checked against it, so read it once.")
        for w in got.warnings:
            print(f"  check: {w}")
    if args.resume:
        # your resume, with preferences that start empty: the example person's address, GPA, schools and answers must never
        # fill your forms (2026-11-22: a friend's first install did exactly that). The examples are kept to read, apart.
        ref = dest / "examples"
        ref.mkdir(exist_ok=True)
        for f in sorted(src.glob("*.json")):
            shutil.copy2(f, ref / f.name)
            target = dest / f.name
            if f.name in ("base_resume.json", "career_profile.json") or target.exists():
                print(f"kept yours  {target}" if target.exists() else f"example     {ref / f.name}")
                continue
            target.write_text(json.dumps(blank(json.loads(f.read_text(encoding="utf-8"))), indent=2), encoding="utf-8")
            print(f"started     {target} (empty: yours to fill)")
        print("\nNext: open http://127.0.0.1:8765/desk (My info) for your address and form answers, and read\n"
              f"{dest / 'base_resume.json'} once. Then run:  python scripts/check_setup.py")
        return 0
    for f in sorted(src.glob("*.json")):
        target = dest / f.name
        if target.exists():
            print(f"kept yours  {target}")
            continue
        shutil.copy2(f, target)
        print(f"copied      {target}")
    print(f"\nNext: replace the example person in {dest / 'base_resume.json'} with your own resume, then run\n"
          f"  python scripts/check_setup.py")
    return 0


def blank(value, key: str = ""):
    """The example's shape with none of its answers: text empty, lists and per-school maps empty, switches off."""
    if key.startswith("_"):
        return value
    if isinstance(value, dict):
        named = {k: blank(v, k) for k, v in value.items()}
        return {} if key in ("education_order", "education_starts", "fields_of_study", "name_overrides", "education_gpas") else named
    if isinstance(value, list):
        return []
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return None
    return ""


if __name__ == "__main__":
    raise SystemExit(main())
