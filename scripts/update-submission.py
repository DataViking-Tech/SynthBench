#!/usr/bin/env python3
"""Update a submission's status in Supabase (pipeline step, stdlib only).

Needs SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY.

Usage:
    update-submission.py <id> rejected  --outcome outcome.json | --reason TEXT
    update-submission.py <id> in_review --outcome outcome.json --review-url URL
    update-submission.py <id> published
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request


def build_patch(
    status: str,
    outcome: dict | None = None,
    reason: str | None = None,
    review_url: str | None = None,
) -> dict:
    if status == "rejected":
        text = reason or (outcome or {}).get("rejection_reason")
        return {"status": status, "rejection_reason": text or "validation failed"}
    if status == "in_review":
        results = (outcome or {}).get("results")
        return {
            "status": status,
            "rejection_reason": None,
            "review_url": review_url,
            "results": results,
            "leaderboard_entry_id": results[0]["run"] if results else None,
        }
    return {"status": "published", "rejection_reason": None}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("id")
    ap.add_argument("status", choices=["rejected", "in_review", "published"])
    ap.add_argument("--outcome", help="outcome.json from score-api-run.py")
    ap.add_argument("--reason")
    ap.add_argument("--review-url")
    args = ap.parse_args(argv)
    if not (args.id.isascii() and args.id.isdigit()):
        ap.error(f"bad submission id {args.id!r}")

    outcome = None
    if args.outcome:
        with open(args.outcome, encoding="utf-8") as f:
            outcome = json.load(f)
    patch = build_patch(args.status, outcome, args.reason, args.review_url)

    key = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
    base = os.environ["SUPABASE_URL"].rstrip("/")
    request = urllib.request.Request(
        f"{base}/rest/v1/submissions?id=eq.{args.id}&select=id",
        method="PATCH",
        data=json.dumps(patch).encode(),
        headers={
            "Content-Type": "application/json",
            "apikey": key,
            "Authorization": f"Bearer {key}",
            "Prefer": "return=representation",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        updated = json.load(response)
    if not updated:
        print(f"error: no submission {args.id}", file=sys.stderr)
        return 1
    print(f"submission {args.id}: {args.status}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
