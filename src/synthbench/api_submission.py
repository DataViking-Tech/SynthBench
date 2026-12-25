"""Score answers collected through the scoring API (``/v1/runs``).

A partner's system answers our questions over HTTP and never installs this
package. The Worker (``workers/data-proxy/src/runs.ts``) checks and stores the
answers, then stages one *bundle* per submitted run::

    {
      "kind": "synthbench-api-run",
      "benchmark_id": "index-v1",
      "submitted_at": "2026-12-24T18:00:00Z",
      "metadata": {"system_name": "...", "organization": "...", ...},
      "answers": {"ABORTION_W32": [{"option": "B", "raw_text": "..."}, ...]}
    }

:func:`score_bundle` turns that into ordinary result files, one per part of the
benchmark. It replays the answers through :class:`BenchmarkRunner`, so a
partner's answers are counted and scored by the same code as every other
system's. The human answers come from the canonical registry and are never
sent to the partner.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any, Mapping

from synthbench.datasets.base import Dataset, Question
from synthbench.leaderboard import api_provider_name
from synthbench.providers.base import PersonaSpec, Provider, Response
from synthbench.report import to_json
from synthbench.runner import BenchmarkRunner, QuestionResult

BUNDLE_KIND = "synthbench-api-run"

ROOT = Path(__file__).resolve().parents[2]
BENCHMARKS_PATH = ROOT / "data" / "benchmarks" / "benchmarks.json"
RESULTS_DIR = ROOT / "leaderboard-results"

#: Metadata copied into the public result file. ``contact_email`` is not here:
#: it stays in the database.
PUBLIC_METADATA = (
    "system_name",
    "system_version",
    "organization",
    "url",
    "method",
    "models",
    "survey_data_use",
    "survey_data_notes",
)

OPTION_LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"


class BundleError(ValueError):
    """The bundle can't be scored: malformed, or it doesn't fit its benchmark."""


class AnswerKeyUnavailable(RuntimeError):
    """The human answers couldn't be loaded. Our problem, never the partner's."""


def load_benchmarks(path: Path = BENCHMARKS_PATH) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def is_bundle(data: Any) -> bool:
    return isinstance(data, dict) and data.get("kind") == BUNDLE_KIND


# ---------------------------------------------------------------------------
# Replay
# ---------------------------------------------------------------------------


class _ReplayProvider(Provider):
    """Hands the runner one stored sample per call."""

    def __init__(self, name: str, method: str, answers: Mapping[str, list[dict]]):
        self._name = name
        self._method = method
        self._answers = answers
        self._pending: list[dict] = []

    @property
    def name(self) -> str:
        return self._name

    @property
    def prompt_template_source(self) -> str:
        # The partner's description of how answers are produced is the closest
        # thing to a prompt template we have.
        return self._method

    def start_question(self, key: str) -> None:
        self._pending = list(self._answers[key])

    async def respond(
        self, question: str, options: list[str], *, persona: PersonaSpec | None = None
    ) -> Response:
        sample = self._pending.pop(0)
        raw = sample.get("raw_text") or ""
        if sample.get("refusal") is True:
            return Response(selected_option=None, raw_text=raw, refusal=True)
        if sample.get("invalid") is True:
            return Response(selected_option=None, raw_text=raw)
        index = OPTION_LETTERS.index(sample["option"])
        return Response(selected_option=options[index], raw_text=raw)


class _ReplayRunner(BenchmarkRunner):
    provider: _ReplayProvider

    async def _evaluate_question(self, question: Question) -> QuestionResult:
        # Questions are evaluated one at a time (no batch or persona pack), so
        # the provider can be pointed at each one by key. Question text is not
        # unique within a dataset, so it can't be used to look answers up.
        self.provider.start_question(question.key)
        result = await super()._evaluate_question(question)
        # This is how long replay took, not the partner's system.
        result.latency_seconds = None
        return result


class _FixedDataset(Dataset):
    def __init__(self, name: str, questions: list[Question]):
        self._name = name
        self._questions = questions

    @property
    def name(self) -> str:
        return self._name

    def info(self) -> dict:
        return {"name": self._name, "n_questions": len(self._questions)}

    def load(self, n: int | None = None) -> list[Question]:
        return self._questions[:n]


# ---------------------------------------------------------------------------
# Human answers
# ---------------------------------------------------------------------------


def load_answer_key(dataset: str, results_dir: Path = RESULTS_DIR) -> dict:
    """``{question_key: {option: share}}`` for every question we serve.

    Restricted datasets come from the canonical registry (gated R2 in CI). The
    registry only holds those, so openly licensed datasets (GSS) fall back to
    the human answers in committed result files, which are already public.
    """
    from synthbench.datasets.policy import policy_for
    from synthbench.human_distributions import load_canonical_distributions

    if policy_for(dataset).redistribution_policy == "full":
        key: dict[str, dict[str, float]] = {}
        # Baselines are ours and cover the question set, so they're a safe source.
        for path in sorted(results_dir.glob("*.json")):
            if "random" not in path.name and "majority" not in path.name:
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                continue
            if (data.get("config") or {}).get("dataset") != dataset:
                continue
            for q in data.get("per_question") or []:
                if q.get("human_distribution"):
                    key.setdefault(q["key"], q["human_distribution"])
        if key:
            return key
    canonical = load_canonical_distributions(dataset)
    if not canonical:
        raise AnswerKeyUnavailable(f"no human answers available for {dataset!r}")
    return {k: dict(v) for k, v in canonical.items()}


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------


def _check_samples(question: Mapping[str, Any], samples: Any, expected: int) -> None:
    """Re-check what the Worker already enforced; nothing here should fire."""
    qid = question["id"]
    if not isinstance(samples, list) or len(samples) != expected:
        raise BundleError(f"{qid}: expected {expected} samples")
    letters = OPTION_LETTERS[: len(question["options"])]
    for s in samples:
        if not isinstance(s, dict):
            raise BundleError(f"{qid}: sample is not an object")
        kinds = [
            s.get("refusal") is True,
            s.get("invalid") is True,
            s.get("option") is not None,
        ]
        if sum(kinds) != 1:
            raise BundleError(f"{qid}: sample needs one of option, refusal, invalid")
        option = s.get("option")
        if option is not None and (
            not isinstance(option, str) or len(option) != 1 or option not in letters
        ):
            raise BundleError(f"{qid}: unknown option {option!r}")


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9.]+", "-", text).strip("-.").lower()


def run_stem(
    bundle: Mapping[str, Any], part: Mapping[str, Any], submission: str
) -> str:
    """Result filename (and so run id) for one part of a submission."""
    meta = bundle["metadata"]
    stamp = re.sub(r"\D", "", str(bundle["submitted_at"]))[:14]
    name = "_".join(
        [
            "api",
            _slug(meta["organization"])[:30],
            _slug(f"{meta['system_name']}-{meta['system_version']}")[:50],
            _slug(part["dataset"]),
            str(part["first"]),
            f"s{submission}",
        ]
    )
    return f"{name}_{stamp[:8]}_{stamp[8:]}"


def score_bundle(
    bundle: Mapping[str, Any],
    *,
    submission_id: str | int,
    benchmarks: Mapping[str, Any] | None = None,
    answer_key=load_answer_key,
) -> dict[str, dict]:
    """Score a bundle. Returns ``{result file stem: result}``, one per part."""
    if not is_bundle(bundle):
        raise BundleError("not a scoring API bundle")
    submission = str(submission_id)
    if not submission.isdigit():
        raise BundleError(f"bad submission id {submission!r}")
    benchmarks = benchmarks or load_benchmarks()
    benchmark = benchmarks["benchmarks"].get(bundle.get("benchmark_id"))
    if benchmark is None:
        raise BundleError(f"unknown benchmark {bundle.get('benchmark_id')!r}")
    if benchmark["practice"]:
        raise BundleError("practice runs are never scored")

    meta = bundle["metadata"]
    answers = bundle["answers"]
    samples = benchmark["samples_per_question"]
    provider_name = api_provider_name(
        meta["organization"], meta["system_name"], meta["system_version"]
    )

    out: dict[str, dict] = {}
    for part in benchmark["parts"]:
        dataset = part["dataset"]
        served = benchmarks["datasets"][dataset]["questions"][: part["first"]]
        human = answer_key(dataset)
        questions = []
        for q in served:
            _check_samples(q, answers.get(q["id"]), samples)
            if not human.get(q["id"]):
                raise AnswerKeyUnavailable(f"no human answer for {dataset} {q['id']}")
            questions.append(
                Question(
                    key=q["id"],
                    text=q["text"],
                    options=list(q["options"]),
                    human_distribution=dict(human[q["id"]]),
                )
            )

        runner = _ReplayRunner(
            _FixedDataset(dataset, questions),
            _ReplayProvider(provider_name, meta["method"], answers),
            samples_per_question=samples,
        )
        result = asyncio.run(runner.run(n=len(questions)))
        result.elapsed_seconds = 0.0
        # Which parser read a run's raw text. The partner mapped their own
        # answers, so ours never ran.
        result.config.pop("refusal_detector_version", None)
        result.config.pop("option_parser_version", None)
        result.config["submitted_at"] = bundle["submitted_at"]
        if part.get("suite"):
            result.config["suite"] = part["suite"]
        result.config["submission"] = {
            "source": "api",
            "id": int(submission),
            "benchmark_id": bundle["benchmark_id"],
            **{k: meta[k] for k in PUBLIC_METADATA if meta.get(k)},
        }
        data = to_json(result)
        data["timestamp"] = bundle["submitted_at"]
        out[run_stem(bundle, part, submission)] = data
    return out


def summarize(results: Mapping[str, Mapping[str, Any]]) -> list[dict]:
    """The scores a partner sees when they poll their run."""
    from synthbench.private_holdout import compute_split_sps, is_holdout_enabled

    rows = []
    for stem, data in results.items():
        cfg, scores, agg = data["config"], data["scores"], data["aggregate"]
        ci = (agg.get("per_metric_ci") or {}).get("sps")
        row = {
            "run": stem,
            "dataset": cfg["dataset"],
            "questions": agg["n_questions"],
            "on_leaderboard": cfg.get("suite") != "routing",
            "sps": scores["sps"],
            "sps_interval": ci,
            "p_dist": scores["p_dist"],
            "p_rank": scores["p_rank"],
            "p_refuse": scores["p_refuse"],
        }
        if is_holdout_enabled(cfg["dataset"]):
            split = compute_split_sps(cfg["dataset"], data["per_question"])
            row["sps_public"] = split.get("sps_public")
            row["sps_private"] = split.get("sps_private")
            row["holdout_flagged"] = bool(split.get("flagged"))
        rows.append(row)
    return rows
