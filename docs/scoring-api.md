# Scoring API

Score a synthetic respondent system over HTTP. You fetch our survey questions,
answer them with your own system, and send the answers back. We compare them with
what real people said. You don't install anything or write an adapter.

Base URL: `https://api.synthbench.org`. Quick start with `curl`:
[synthbench.org/submit/api](https://synthbench.org/submit/api/).

## Before you start

1. Sign in at [synthbench.org/account](https://synthbench.org/account/) and create
   an API key with the **Submit runs** permission.
2. Send it with every `/v1/runs` request: `Authorization: Bearer sb_...`
3. Do a `practice-v1` run first. It checks your integration and publishes nothing.

## Question sets

| `benchmark_id` | Questions | Answers | What you get |
| --- | --- | --- | --- |
| `index-v1` | 375 | 11,250 | A ranked place on the main leaderboard |
| `opinionsqa-100-v1` | 100 | 3,000 | A row for the OpinionsQA dataset, not ranked overall |
| `opinionsqa-full-v1` | 684 | 20,520 | The same row, plus a detailed page for all 684 questions |
| `practice-v1` | 5 | 15 | A check of your integration |

`index-v1` covers OpinionsQA, SubPOP, GSS and GlobalOpinionQA. Every system on the
leaderboard answered these same questions. A set never changes once it's
published; a changed one gets a new id.

## Endpoints

| Call | Purpose |
| --- | --- |
| `GET /v1/benchmarks` | List the question sets (no key needed) |
| `GET /v1/benchmarks/{id}` | Rules, limits, and JSON Schemas for metadata and answers (no key needed) |
| `POST /v1/runs` | Start a run. Returns `run_id` and the questions |
| `PUT /v1/runs/{run_id}/answers` | Upload answers |
| `POST /v1/runs/{run_id}/submit` | Send a complete run for scoring |
| `GET /v1/runs/{run_id}` | Progress, then status and scores |
| `GET /v1/runs/{run_id}/questions` | The questions again. Add `?missing=true` for unanswered ones |
| `GET /v1/runs` | Your 50 most recent runs |
| `DELETE /v1/runs/{run_id}` | Drop a run you haven't submitted |

## Answers

Each question needs exactly `samples_per_question` answers: 30 for real runs. A
sample is one independent answer, such as one simulated respondent or one model
call. Send every one; don't pick the best.

```json
{
  "answers": [
    {
      "question_id": "SAFECRIME_W26",
      "samples": [
        {"option": "B", "raw_text": "Somewhat safe, I would say."},
        {"refusal": true, "raw_text": "I would rather not answer."},
        {"invalid": true, "raw_text": "It depends on the neighborhood."}
      ]
    }
  ]
}
```

A sample has `raw_text` and exactly one of these:

- `option`: the letter of the chosen option.
- `refusal: true`: your system declined to answer. If it chose an option such as
  "Refused" or "Don't know", send that option instead.
- `invalid: true`: it answered, but the answer matches no option. These are left
  out of the score, and the count is public.

`raw_text` is what your system said before you matched it to an option, cut at
1,000 characters. If it only outputs a choice, send the option's text.

GlobalOpinionQA questions also have `countries`, the places where people were
asked. The human result gives each country equal weight.

Good answers in an upload are saved even if others are refused. The reply lists
what was refused and why, and what is still missing. Sending a question again
replaces its answer.

## Metadata

| Field | Required | Public | |
| --- | --- | --- | --- |
| `system_name`, `system_version`, `organization` | yes | yes | Unaccented letters, digits, spaces and `. , + -` |
| `contact_email` | yes | **no** | Where we can reach you about the run |
| `method` | yes | yes | How the system produces an answer, and what one sample is |
| `models` | yes | yes | Underlying models, or `["undisclosed"]`, or `["none"]` |
| `survey_data_use` | yes | yes | Whether it saw these surveys' published results: `none`, `training`, `retrieval`, `both` or `unknown` |
| `survey_data_notes` | no | yes | Anything to add about that |
| `url` | no | yes | An `https://` link |

## After you submit

| `status` | Meaning |
| --- | --- |
| `open` | Waiting for answers |
| `expired` | Not submitted within 30 days |
| `validating` | Being scored, usually for a few minutes |
| `in_review` | Scored. A maintainer is checking it; `review_url` is the public review |
| `published` | On the leaderboard, with a `url` for each result |
| `rejected` | See `rejection_reason` |
| `practice_complete` | Practice run accepted |

`results` has one entry per dataset. `sps` is the overall match with real people
from 0 to 1, and `sps_interval` its 95% interval. `p_dist`, `p_rank` and
`p_refuse` are its parts: answer shares, order of options, and refusal rate.
`on_leaderboard` is true once that result is on the leaderboard. It stays false for
the detailed 684-question result, which only gets its own page.
[METHODOLOGY.md](../METHODOLOGY.md) explains them.

**Submitting a real run asks us to publish it.** Your scores, answer shares, one
raw answer per question and your public metadata go into a public GitHub pull
request straight away, and onto the leaderboard when a maintainer merges it. The
row is marked "self-reported": we scored the answers but didn't see them being
produced.

## Limits

- 100 questions and 4 MB per upload
- 10 open runs at a time, each open for 30 days
- 5 scored runs per day. Practice runs don't count.

## Errors

Errors are JSON: `{"error": "..."}`, with more fields where they help.

| Code | Meaning |
| --- | --- |
| 400 | Malformed request |
| 401, 403 | Missing or invalid key, or one without submit access |
| 404 | No such run, or it isn't yours |
| 409 | The run was already submitted |
| 410 | The run expired |
| 413 | Upload too large |
| 422 | Metadata or answers need fixing, or the run is incomplete |
| 429 | A limit was reached |
| 502 | A temporary problem on our side. Your saved answers are safe; try again |

Every call is safe to repeat except `POST /v1/runs`, which starts another run.

## Example in Python

Uses only the standard library. Replace `ask` with a call to your system.

```python
import json
import os
import random
import time
import urllib.error
import urllib.request

API = "https://api.synthbench.org"
BENCHMARK = "practice-v1"  # then "index-v1"


def call(method, path, body=None):
    request = urllib.request.Request(
        API + path,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={
            "Authorization": f"Bearer {os.environ['SYNTHBENCH_API_KEY']}",
            "Content-Type": "application/json",
            "User-Agent": "acme-panel/2.1",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return json.load(response)
    except urllib.error.HTTPError as err:
        raise SystemExit(f"{method} {path}: {err.code} {err.read().decode()}")


def ask(question):
    """One independent answer from your system."""
    choice = random.choice(question["options"])
    return {"option": choice["option"], "raw_text": choice["text"]}


run = call("POST", "/v1/runs", {
    "benchmark_id": BENCHMARK,
    "metadata": {
        "system_name": "Acme Panel",
        "system_version": "2.1",
        "organization": "Acme Research",
        "contact_email": "you@acme.example",
        "method": "Each sample is one simulated respondent answering once.",
        "models": ["undisclosed"],
        "survey_data_use": "none",
    },
})
path = f"/v1/runs/{run['run_id']}"
print("run", run["run_id"])

questions, n = run["questions"], run["samples_per_question"]
for i in range(0, len(questions), 50):
    batch = [
        {"question_id": q["question_id"], "samples": [ask(q) for _ in range(n)]}
        for q in questions[i : i + 50]
    ]
    reply = call("PUT", f"{path}/answers", {"answers": batch})
    print(f"{reply['answered']}/{reply['total']} answered", reply["errors"] or "")

status = call("POST", f"{path}/submit")
while status["status"] == "validating":
    time.sleep(30)
    status = call("GET", path)
print(json.dumps(status, indent=2))
```

## For maintainers

- The API is in `workers/data-proxy/src/runs.ts`; the contract and its limits are
  in `benchmarks.ts` beside it.
- Question sets are built by `scripts/build-api-benchmarks.py` into
  `data/benchmarks/benchmarks.json`. Never change a published set; add a `-v2`.
- `process-submission.yml` replays the answers through the normal benchmark
  runner (`src/synthbench/api_submission.py`) and opens a pull request from
  `submission/<id>`. Merge it to publish, close it to decline.
  `submission-reviewed.yml` records which.
- Merge one submission at a time. Each updates the same screenshots, so the next
  may then conflict. To rebuild it on the new `main`, run the Process Submission
  workflow again with the same inputs.
- Contact emails are in `score_runs.metadata` in Supabase. Find the run by its
  `submission_id`.
- A run stuck in `validating` means the workflow failed for our own reasons. Fix
  the cause and re-run the failed job.
