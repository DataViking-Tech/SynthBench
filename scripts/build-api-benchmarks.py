#!/usr/bin/env python3
"""Build ``data/benchmarks/benchmarks.json``, the question sets the scoring API serves.

The Worker bundles this file (``workers/data-proxy/src/benchmarks.ts``) and the
submission pipeline scores against it (``synthbench.api_submission``), so both
sides always agree on the questions. It holds question text, options and who was
surveyed. It never holds human answers.

Sources:

- the four 100-question sets every leaderboard system runs (75 for GSS) come
  from the newest committed run of each, so partners answer exactly the
  questions, in exactly the wording, that other systems did;
- the full OpinionsQA set (684) comes from the newest committed 684-question run;
- GlobalOpinionQA's surveyed countries come from the local dataset cache
  (``~/.synthbench/data/globalopinionqa/questions.json``) when present, else are
  carried over from the existing output file.

A benchmark id is a promise: once a partner has started a run, its questions must
not change. To change a set, add a new ``-v2`` benchmark instead.

Usage: python scripts/build-api-benchmarks.py [--check]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from synthbench.datasets.globalopinionqa import canonical_country  # noqa: E402

RESULTS = ROOT / "leaderboard-results"
OUT = ROOT / "data" / "benchmarks" / "benchmarks.json"
GOQA_CACHE = Path.home() / ".synthbench" / "data" / "globalopinionqa" / "questions.json"

#: Questions per dataset in the sets every leaderboard system runs.
CORE_SIZES = {"opinionsqa": 100, "subpop": 100, "gss": 75, "globalopinionqa": 100}
OPINIONSQA_FULL = 684

POPULATIONS = {
    "opinionsqa": "U.S. adults",
    "subpop": "U.S. adults (average over 22 demographic groups)",
    "gss": "U.S. adults",
    "globalopinionqa": (
        "Adults in the countries listed on each question, each country weighted equally"
    ),
}

BENCHMARKS = {
    "index-v1": {
        "title": "SynthBench Index",
        "description": (
            "All four core datasets. The only set that earns a ranked place on "
            "the main leaderboard."
        ),
        "samples_per_question": 30,
        "practice": False,
        "parts": [
            {"dataset": ds, "first": n, "suite": None} for ds, n in CORE_SIZES.items()
        ],
    },
    "opinionsqa-100-v1": {
        "title": "OpinionsQA, 100 questions",
        "description": (
            "U.S. opinion questions only. Listed on the OpinionsQA leaderboard, "
            "not ranked on the main one."
        ),
        "samples_per_question": 30,
        "practice": False,
        "parts": [{"dataset": "opinionsqa", "first": 100, "suite": None}],
    },
    "opinionsqa-full-v1": {
        "title": "OpinionsQA, all 684 questions",
        "description": (
            "Every OpinionsQA question. The first 100 give the same leaderboard "
            "entry as opinionsqa-100-v1; all 684 get their own detailed run page."
        ),
        "samples_per_question": 30,
        "practice": False,
        "parts": [
            {"dataset": "opinionsqa", "first": 100, "suite": None},
            # "routing" is the suite tag that keeps larger question sets off the
            # leaderboard (publish.is_routing_suite_run).
            {"dataset": "opinionsqa", "first": OPINIONSQA_FULL, "suite": "routing"},
        ],
    },
    "practice-v1": {
        "title": "Practice",
        "description": (
            "Five questions for testing your integration. Checked but never "
            "scored or published."
        ),
        "samples_per_question": 3,
        "practice": True,
        "parts": [{"dataset": "opinionsqa", "first": 5, "suite": None}],
    },
}


def _newest_run(dataset: str, n: int) -> list[dict]:
    """per_question rows of the newest schema-v2 run with exactly *n* questions."""
    best: tuple[str, list[dict]] | None = None
    for path in sorted(RESULTS.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("schema_version") != 2:
            continue
        rows = data.get("per_question") or []
        config = data.get("config") or {}
        if config.get("dataset") != dataset or len(rows) != n:
            continue
        if (config.get("submission") or {}).get("source") == "api":
            continue  # never derive the question sets from an API submission
        stamp = str(data.get("timestamp") or "")
        if best is None or stamp > best[0]:
            best = (stamp, rows)
    if best is None:
        raise SystemExit(f"no committed {n}-question {dataset} run to build from")
    return best[1]


def _countries(existing: dict) -> dict[str, list[str]]:
    if GOQA_CACHE.exists():
        rows = json.loads(GOQA_CACHE.read_text(encoding="utf-8"))["questions"]
        return {
            q["key"]: sorted({canonical_country(c) for c in q["selections"]})
            for q in rows
        }
    prior = (existing.get("datasets") or {}).get("globalopinionqa") or {}
    return {
        q["id"]: q["countries"] for q in prior.get("questions", []) if "countries" in q
    }


def build(existing: dict) -> dict:
    countries = _countries(existing)
    datasets = {}
    for ds, n in CORE_SIZES.items():
        rows = _newest_run(ds, OPINIONSQA_FULL if ds == "opinionsqa" else n)
        if ds == "opinionsqa":
            leaderboard_keys = [q["key"] for q in _newest_run(ds, n)]
            by_key = {q["key"]: q for q in rows}
            rest = [q for q in rows if q["key"] not in set(leaderboard_keys)]
            rows = [by_key[k] for k in leaderboard_keys] + rest
        questions = []
        for q in rows:
            item = {"id": q["key"], "text": q["text"], "options": q["options"]}
            if ds == "globalopinionqa":
                item["countries"] = countries[q["key"]]
            questions.append(item)
        datasets[ds] = {"population": POPULATIONS[ds], "questions": questions}

    ids = [q["id"] for d in datasets.values() for q in d["questions"]]
    if len(ids) != len(set(ids)):
        raise SystemExit("question ids are not unique across datasets")
    return {"benchmarks": BENCHMARKS, "datasets": datasets}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument(
        "--check", action="store_true", help="exit 1 if the file is out of date"
    )
    args = ap.parse_args()
    current = OUT.read_text(encoding="utf-8") if OUT.exists() else "{}"
    text = json.dumps(build(json.loads(current)), indent=1, ensure_ascii=False) + "\n"
    if args.check:
        if text != current:
            print(f"{OUT.relative_to(ROOT)} is out of date", file=sys.stderr)
            return 1
        return 0
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(text, encoding="utf-8")
    print(f"wrote {OUT.relative_to(ROOT)} ({len(text):,} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
