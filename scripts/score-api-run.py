#!/usr/bin/env python3
"""Score a scoring-API bundle and prepare it for review (pipeline step).

Runs in process-submission.yml with R2 credentials. Reads the staged bundle,
scores it (``synthbench.api_submission``), validates each result, and writes to
the output directory:

    results/<run id>.json   result files, ready for leaderboard-results/
    outcome.json            {"ok", "title", "rejection_reason", "results"}
    review.md               pull request description

Exits 0 when the submission was judged, whether it passed or not (see
``outcome.json``). Any other exit is our failure, not the partner's: the
submission stays in "validating" and the workflow run turns red.

Usage: python scripts/score-api-run.py <bundle.json> <submission id> <out dir>
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from synthbench.api_submission import (
    PUBLIC_METADATA,
    load_answer_key,
    score_bundle,
    summarize,
)
from synthbench.validation import validate_submission


def _review_markdown(
    bundle: dict, submission: str, rows: list[dict], warnings: list[str]
) -> str:
    """PR description. Partner text goes in an indented code block, where it
    can't mention anyone, link anywhere or break the layout."""
    meta = {
        k: bundle["metadata"][k] for k in PUBLIC_METADATA if bundle["metadata"].get(k)
    }
    described = json.dumps(meta, indent=2, ensure_ascii=False)
    lines = [
        f"Scoring API submission {submission}, benchmark `{bundle['benchmark_id']}`.",
        "",
        "**Merging publishes these scores. Closing without merging declines them.**",
        "",
        "| Dataset | Questions | SPS | 95% interval | Holdout check (public / private) |",
        "| --- | --- | --- | --- | --- |",
    ]
    for r in rows:
        ci = r["sps_interval"]
        interval = f"{ci[0]:.3f} to {ci[1]:.3f}" if ci else "n/a"
        split = "n/a"
        if r.get("sps_public") is not None and r.get("sps_private") is not None:
            split = f"{r['sps_public']:.3f} / {r['sps_private']:.3f}"
            if r["holdout_flagged"]:
                split += " (gap too large)"
        name = (
            r["dataset"] if r["on_leaderboard"] else f"{r['dataset']} (run page only)"
        )
        lines.append(
            f"| {name} | {r['questions']} | {r['sps']:.3f} | {interval} | {split} |"
        )
    lines += ["", "What the submitter says about the system (not checked):", ""]
    lines += [f"    {line}" for line in described.splitlines()]
    lines += ["", "Before merging:", ""]
    lines += [
        "- [ ] The organization is who it says it is. The contact email is in "
        "`score_runs.metadata` in Supabase.",
        "- [ ] The scores are plausible for the method described.",
        "- [ ] Any warnings below have an explanation.",
        "",
        f"Validation warnings: {len(warnings) or 'none'}",
        "",
    ]
    lines += [f"    {w}" for w in warnings[:40]]
    if len(warnings) > 40:
        lines.append(f"    ... and {len(warnings) - 40} more")
    return "\n".join(lines) + "\n"


def main(bundle_path: Path, submission: str, out: Path) -> int:
    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    keys: dict[str, dict] = {}

    def answer_key(dataset: str) -> dict:
        if dataset not in keys:
            keys[dataset] = load_answer_key(dataset)
        return keys[dataset]

    results = score_bundle(bundle, submission_id=submission, answer_key=answer_key)

    errors: list[str] = []
    warnings: list[str] = []
    for stem, data in results.items():
        report = validate_submission(
            data,
            source=stem,
            tier3=True,
            canonical_distributions=keys[data["config"]["dataset"]],
            require_scored=True,
        )
        label = f"{data['config']['dataset']} ({data['aggregate']['n_questions']})"
        errors += [f"{label}: {i.message}" for i in report.errors]
        warnings += [f"{label}: {i.code}: {i.message}" for i in report.warnings]

    from synthbench.run_validity import is_invalid_run

    for data in results.values():
        invalid, reason, _ = is_invalid_run(data)
        if invalid:
            errors.append(f"{data['config']['dataset']}: {reason}")

    rows = summarize(results)
    meta = bundle["metadata"]
    (out / "results").mkdir(parents=True, exist_ok=True)
    for stem, data in results.items():
        (out / "results" / f"{stem}.json").write_text(
            json.dumps(data, indent=2) + "\n", encoding="utf-8"
        )
    (out / "outcome.json").write_text(
        json.dumps(
            {
                "ok": not errors,
                "title": f"Submission {submission}: {meta['system_name']} "
                f"{meta['system_version']} ({meta['organization']})",
                "rejection_reason": "; ".join(errors)[:1000] or None,
                # The partner sees these. The holdout split is for reviewers: it
                # uses a two-part score that doesn't line up with SPS.
                "results": [
                    {
                        k: v
                        for k, v in r.items()
                        if k not in ("sps_public", "sps_private")
                    }
                    for r in rows
                ],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (out / "review.md").write_text(
        _review_markdown(bundle, submission, rows, warnings), encoding="utf-8"
    )
    print(
        f"{len(results)} result(s), {len(errors)} error(s), {len(warnings)} warning(s)"
    )
    for line in errors:
        print(f"  error: {line}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    sys.exit(main(Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])))
