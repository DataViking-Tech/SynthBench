#!/usr/bin/env python3
"""Build ``data/benchmarks/benchmarks.json``, the question sets the scoring API serves.

The Worker bundles this file (``workers/data-proxy/src/benchmarks.ts``) and the
submission pipeline scores against it (``synthbench.api_submission``), so both
sides always agree on the questions. It holds question text, options and who was
surveyed. It never holds human answers.

Sources:

- the four 100-question sets every leaderboard system runs (75 for GSS) come
  from the newest committed run of each, so partners answer exactly the
  questions, in exactly the wording, that other systems did. They always come
  first in their dataset; the rest follow in the dataset's own order;
- the full OpinionsQA (684) and NTIA (79) sets come from the newest committed
  runs of that size. GSS has only its 75;
- the full SubPOP and GlobalOpinionQA sets, and GlobalOpinionQA's surveyed
  countries, come from the local dataset caches
  (``<data dir>/<dataset>/questions.json``) when present, else are carried over
  from the existing output file.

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

from synthbench.datasets.globalopinionqa import (  # noqa: E402
    GlobalOpinionQADataset,
    canonical_country,
)
from synthbench.datasets.policy import policy_for  # noqa: E402
from synthbench.datasets.subpop import SubPOPDataset  # noqa: E402

RESULTS = ROOT / "leaderboard-results"
OUT = ROOT / "data" / "benchmarks" / "benchmarks.json"
DATA_DIR = Path.home() / ".synthbench" / "data"
NTIA = "ntia (Nov 2023)"

#: Questions per dataset in the sets every leaderboard system runs.
CORE_SIZES = {"opinionsqa": 100, "subpop": 100, "gss": 75, "globalopinionqa": 100}
#: Every question we hold human answers for.
FULL_SIZES = {
    "opinionsqa": 684,
    "subpop": 3344,
    "gss": 75,
    "globalopinionqa": 2555,
    NTIA: 79,
}
ADAPTERS = {"subpop": SubPOPDataset, "globalopinionqa": GlobalOpinionQADataset}

POPULATIONS = {
    "opinionsqa": "U.S. adults",
    "subpop": "U.S. adults (average over 22 demographic groups)",
    "gss": "U.S. adults",
    "globalopinionqa": (
        "Adults in the countries listed on each question, each country weighted equally"
    ),
    NTIA: "U.S. households and people aged 3 and over, as each question says",
}

LICENSES = {
    "opinionsqa": "Pew Research Center terms of use",
    "subpop": "CC BY-NC-SA 4.0",
    "gss": "Public domain",
    "globalopinionqa": "CC BY-NC-SA 4.0",
    NTIA: "Public domain",
}


def _full_parts(dataset: str) -> list[dict]:
    """The leaderboard's questions, then every question if there are more."""
    core, full = CORE_SIZES.get(dataset), FULL_SIZES[dataset]
    parts = [{"dataset": dataset, "first": core or full, "suite": None}]
    if core and core < full:
        # "routing" is the suite tag that keeps larger question sets off the
        # leaderboard (publish.is_routing_suite_run).
        parts.append({"dataset": dataset, "first": full, "suite": "routing"})
    return parts


def _full(title: str, description: str, *datasets: str) -> dict:
    return {
        "title": title,
        "description": description,
        "samples_per_question": 30,
        "practice": False,
        "parts": [part for ds in datasets for part in _full_parts(ds)],
    }


BENCHMARKS = {
    "index-v1": {
        "title": "SynthBench Index",
        "description": (
            "The four core datasets. The smallest set that earns a ranked place "
            "on the main leaderboard."
        ),
        "samples_per_question": 30,
        "practice": False,
        "parts": [
            {"dataset": ds, "first": n, "suite": None} for ds, n in CORE_SIZES.items()
        ],
    },
    "all-v1": _full(
        "Every question",
        "Every question in all five datasets. Includes the SynthBench Index, so "
        "it earns the same ranked place, plus a detailed page for each full dataset.",
        *FULL_SIZES,
    ),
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
    "opinionsqa-full-v1": _full(
        "OpinionsQA, all 684 questions",
        "Every OpinionsQA question. The first 100 give the same leaderboard "
        "entry as opinionsqa-100-v1; all 684 get their own detailed run page.",
        "opinionsqa",
    ),
    "subpop-full-v1": _full(
        "SubPOP, all 3,344 questions",
        "Every SubPOP question. The first 100 go on the SubPOP leaderboard; all "
        "3,344 get their own detailed run page.",
        "subpop",
    ),
    "globalopinionqa-full-v1": _full(
        "GlobalOpinionQA, all 2,555 questions",
        "Every GlobalOpinionQA question. The first 100 go on the GlobalOpinionQA "
        "leaderboard; all 2,555 get their own detailed run page.",
        "globalopinionqa",
    ),
    "gss-full-v1": _full(
        "GSS, all 75 questions",
        "Every General Social Survey question. Listed on the GSS leaderboard.",
        "gss",
    ),
    "ntia-full-v1": _full(
        "NTIA, all 79 questions",
        "Yes/no facts about internet use, from November 2023. Shown for "
        "reference; it doesn't count toward the main leaderboard.",
        NTIA,
    ),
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


def _prior(existing: dict, dataset: str) -> list[dict]:
    return ((existing.get("datasets") or {}).get(dataset) or {}).get("questions", [])


def _all_questions(dataset: str, data_dir: Path, existing: dict) -> list[dict]:
    """Every question of *dataset* as ``{"id", "text", "options"}``."""
    adapter = ADAPTERS.get(dataset)
    if adapter is None:
        rows = _newest_run(dataset, FULL_SIZES[dataset])
        return [
            {"id": q["key"], "text": q["text"], "options": q["options"]} for q in rows
        ]
    if (data_dir / dataset / "questions.json").exists():
        return [
            {"id": q.key, "text": q.text, "options": q.options}
            for q in adapter(data_dir=data_dir / dataset).load()
        ]
    return _prior(existing, dataset)


def _countries(data_dir: Path, existing: dict) -> dict[str, list[str]]:
    cache = data_dir / "globalopinionqa" / "questions.json"
    if cache.exists():
        rows = json.loads(cache.read_text(encoding="utf-8"))["questions"]
        return {
            q["key"]: sorted({canonical_country(c) for c in q["selections"]})
            for q in rows
        }
    return {q["id"]: q["countries"] for q in _prior(existing, "globalopinionqa")}


def build(existing: dict, data_dir: Path = DATA_DIR) -> dict:
    countries = _countries(data_dir, existing)
    datasets = {}
    for ds, size in FULL_SIZES.items():
        by_id = {q["id"]: q for q in _all_questions(ds, data_dir, existing)}
        if len(by_id) != size:
            raise SystemExit(f"{ds}: expected {size} questions, found {len(by_id)}")
        core = (
            [q["key"] for q in _newest_run(ds, CORE_SIZES[ds])]
            if ds in CORE_SIZES
            else []
        )
        ordered = [*core, *(k for k in by_id if k not in set(core))]
        questions = []
        for key in ordered:
            q = by_id[key]
            item = {"id": key, "text": q["text"], "options": q["options"]}
            if ds == "globalopinionqa":
                item["countries"] = countries[key]
            questions.append(item)
        policy = policy_for(ds)
        datasets[ds] = {
            "population": POPULATIONS[ds],
            "license": LICENSES[ds],
            "source": policy.citation,
            "source_url": policy.license_url,
            "questions": questions,
        }

    ids = [q["id"] for d in datasets.values() for q in d["questions"]]
    if len(ids) != len(set(ids)):
        raise SystemExit("question ids are not unique across datasets")
    return {"benchmarks": BENCHMARKS, "datasets": datasets}


def render(data: dict) -> str:
    """JSON with one question per line, which keeps the file small and diffable."""

    def line(value: object) -> str:
        return json.dumps(value, ensure_ascii=False)

    benchmarks = json.dumps(data["benchmarks"], indent=1).replace("\n", "\n ")
    datasets = []
    for name, d in data["datasets"].items():
        head = "".join(
            f"   {line(k)}: {line(v)},\n" for k, v in d.items() if k != "questions"
        )
        rows = ",\n".join(f"    {line(q)}" for q in d["questions"])
        datasets.append(
            f'  {line(name)}: {{\n{head}   "questions": [\n{rows}\n   ]\n  }}'
        )
    return (
        f'{{\n "benchmarks": {benchmarks},\n "datasets": {{\n'
        + ",\n".join(datasets)
        + "\n }\n}\n"
    )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument(
        "--check", action="store_true", help="exit 1 if the file is out of date"
    )
    ap.add_argument(
        "--data-dir",
        type=Path,
        default=DATA_DIR,
        help="local dataset caches (default: ~/.synthbench/data)",
    )
    args = ap.parse_args()
    current = OUT.read_text(encoding="utf-8") if OUT.exists() else "{}"
    data = build(json.loads(current), args.data_dir)
    text = render(data)
    if json.loads(text) != data:
        raise SystemExit("rendered file doesn't match the data")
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
