"""Scoring API: bundles become ordinary, valid, correctly counted result files."""

from __future__ import annotations

import importlib.util
import json
import random
import re
import shutil
from pathlib import Path

import pytest

from synthbench import api_submission as api
from synthbench.leaderboard import (
    api_provider_name,
    display_provider_name,
    is_ensemble_provider,
    provider_framework,
)
from synthbench.validation import validate_submission

ROOT = Path(__file__).resolve().parents[1]
BENCH = api.load_benchmarks()

METADATA = {
    "system_name": "Acme Panel",
    "system_version": "2.1",
    "organization": "Acme Research",
    "contact_email": "private@example.com",
    "method": "Thirty simulated respondents answer each question.",
    "models": ["undisclosed"],
    "survey_data_use": "none",
}


def _questions(benchmark_id: str) -> dict[str, dict]:
    out = {}
    for part in BENCH["benchmarks"][benchmark_id]["parts"]:
        qs = BENCH["datasets"][part["dataset"]]["questions"][: part["first"]]
        out.update({q["id"]: {**q, "dataset": part["dataset"]} for q in qs})
    return out


def _fake_key(dataset: str) -> dict:
    """Made-up human answers, stable per question."""
    key = {}
    for q in BENCH["datasets"][dataset]["questions"]:
        rng = random.Random(q["id"])
        weights = [rng.random() + 0.05 for _ in q["options"]]
        key[q["id"]] = {o: w / sum(weights) for o, w in zip(q["options"], weights)}
    return key


def _bundle(benchmark_id: str = "opinionsqa-100-v1", seed: int = 1) -> dict:
    rng = random.Random(seed)
    n = BENCH["benchmarks"][benchmark_id]["samples_per_question"]
    answers = {}
    for qid, q in _questions(benchmark_id).items():
        human = _fake_key(q["dataset"])[qid] if seed < 0 else None
        weights = (
            list(human.values()) if human else [rng.random() for _ in q["options"]]
        )
        picks = rng.choices(range(len(q["options"])), weights=weights, k=n)
        answers[qid] = [
            {"option": api.OPTION_LETTERS[i], "raw_text": f"I'd say {q['options'][i]}"}
            for i in picks
        ]
    return {
        "kind": api.BUNDLE_KIND,
        "benchmark_id": benchmark_id,
        "submitted_at": "2026-12-24T18:05:06.123Z",
        "metadata": dict(METADATA),
        "answers": answers,
    }


# ---------- Question sets ----------


def test_question_sets_carry_no_human_answers():
    for ds in BENCH["datasets"].values():
        for q in ds["questions"]:
            assert set(q) <= {"id", "text", "options", "countries"}
            assert 2 <= len(q["options"]) <= len(api.OPTION_LETTERS)
            assert len(set(q["options"])) == len(q["options"])


@pytest.mark.parametrize("dataset", ["opinionsqa", "subpop", "gss", "globalopinionqa"])
def test_leaderboard_sets_match_what_other_systems_answered(dataset):
    """Same questions, wording and options as the runs already on the leaderboard."""
    part = next(
        p for p in BENCH["benchmarks"]["index-v1"]["parts"] if p["dataset"] == dataset
    )
    served = BENCH["datasets"][dataset]["questions"][: part["first"]]
    matched = 0
    for path in (ROOT / "leaderboard-results").glob("*.json"):
        if dataset not in path.name or "haiku-5.5" not in path.name:
            continue
        data = json.loads(path.read_text())
        rows = data["per_question"]
        if data.get("schema_version") != 2 or len(rows) != part["first"]:
            continue
        assert [(q["key"], q["text"], q["options"]) for q in rows] == [
            (q["id"], q["text"], q["options"]) for q in served
        ], path.name
        matched += 1
    assert matched, "no run to compare with"


# ---------- Counting ----------


def test_counts_refusals_and_unreadable_answers_like_the_runner():
    bundle = _bundle()
    qid, q = next(iter(_questions("opinionsqa-100-v1").items()))
    bundle["answers"][qid] = (
        [{"option": "A", "raw_text": "a"}] * 15
        + [{"option": "B", "raw_text": "b"}] * 5
        + [{"refusal": True, "raw_text": "no comment"}] * 5
        + [{"invalid": True, "raw_text": "??"}] * 5
    )
    (data,) = api.score_bundle(
        bundle, submission_id=7, benchmarks=BENCH, answer_key=_fake_key
    ).values()
    row = data["per_question"][0]
    assert row["key"] == qid
    assert row["model_distribution"][q["options"][0]] == 0.75
    assert row["model_distribution"][q["options"][1]] == 0.25
    assert row["model_refusal_rate"] == 0.2  # 5 of the 25 readable answers
    assert row["n_samples"] == 25
    assert row["n_parse_failures"] == 5


def test_questions_with_identical_text_keep_their_own_answers():
    seen: dict[str, list[str]] = {}
    for qid, q in _questions("index-v1").items():
        seen.setdefault(f"{q['dataset']}|{q['text']}", []).append(qid)
    first, second = next(ids for ids in seen.values() if len(ids) > 1)[:2]
    bundle = _bundle("index-v1")
    bundle["answers"][first] = [{"option": "A", "raw_text": "a"}] * 30
    bundle["answers"][second] = [{"option": "B", "raw_text": "b"}] * 30
    results = api.score_bundle(
        bundle, submission_id=7, benchmarks=BENCH, answer_key=_fake_key
    )
    rows = {q["key"]: q for d in results.values() for q in d["per_question"]}
    assert list(rows[first]["model_distribution"].values())[0] == 1.0
    assert list(rows[second]["model_distribution"].values())[1] == 1.0


# ---------- Result files ----------


def test_index_run_gives_one_valid_file_per_core_dataset():
    results = api.score_bundle(
        _bundle("index-v1"), submission_id=42, benchmarks=BENCH, answer_key=_fake_key
    )
    assert [d["config"]["dataset"] for d in results.values()] == [
        "opinionsqa",
        "subpop",
        "gss",
        "globalopinionqa",
    ]
    for stem, data in results.items():
        report = validate_submission(
            data,
            tier3=True,
            canonical_distributions=_fake_key(data["config"]["dataset"]),
            require_scored=True,
        )
        assert report.ok, report.format()
        assert stem.endswith("_s42_20261224_180506")
        assert "suite" not in data["config"]
        assert "latency_seconds" not in data["aggregate"]


def test_contact_email_never_reaches_a_result():
    results = api.score_bundle(
        _bundle(), submission_id=1, benchmarks=BENCH, answer_key=_fake_key
    )
    assert "private@example.com" not in json.dumps(results)


def test_full_set_gives_a_leaderboard_file_and_a_run_page_file():
    results = list(
        api.score_bundle(
            _bundle("opinionsqa-full-v1"),
            submission_id=1,
            benchmarks=BENCH,
            answer_key=_fake_key,
        ).values()
    )
    assert [len(d["per_question"]) for d in results] == [100, 684]
    assert [d["config"].get("suite") for d in results] == [None, "routing"]
    assert [
        r["on_leaderboard"] for r in api.summarize({"a": results[0], "b": results[1]})
    ] == [True, False]


def test_every_question_of_every_dataset_is_offered():
    datasets = BENCH["datasets"]
    assert {ds: len(d["questions"]) for ds, d in datasets.items()} == {
        "opinionsqa": 684,
        "subpop": 3344,
        "gss": 75,
        "globalopinionqa": 2555,
        "ntia (Nov 2023)": 79,
    }
    assert len(_questions("all-v1")) == 6737
    # The registries list every question we know the wording of.
    for path in (ROOT / "data" / "question-text-registries").glob("*.json"):
        known = json.loads(path.read_text(encoding="utf-8"))["questions"]
        served = {q["id"]: q["text"] for q in datasets[path.stem]["questions"]}
        assert served == known
    for d in datasets.values():
        assert d["source"] and d["license"] and d["source_url"].startswith("https://")
        for q in d["questions"]:
            assert 2 <= len(set(q["options"])) == len(q["options"]) <= 26, q["id"]


def test_a_run_of_everything_includes_the_ranked_index():
    results = api.score_bundle(
        _bundle("all-v1"), submission_id=7, benchmarks=BENCH, answer_key=_fake_key
    )
    sizes = [
        (d["config"]["dataset"], len(d["per_question"]), d["config"].get("suite"))
        for d in results.values()
    ]
    assert sizes == [
        ("opinionsqa", 100, None),
        ("opinionsqa", 684, "routing"),
        ("subpop", 100, None),
        ("subpop", 3344, "routing"),
        ("gss", 75, None),
        ("globalopinionqa", 100, None),
        ("globalopinionqa", 2555, "routing"),
        ("ntia (Nov 2023)", 79, None),
    ]
    # Run ids become file names and URLs.
    assert all(re.fullmatch(r"[A-Za-z0-9._-]+", stem) for stem in results)


def test_better_answers_score_higher():
    def sps(seed):
        (d,) = api.score_bundle(
            _bundle(seed=seed), submission_id=1, benchmarks=BENCH, answer_key=_fake_key
        ).values()
        return d["scores"]["sps"]

    assert sps(-1) > sps(1) + 0.1  # seed -1 draws from the (fake) human answers


# ---------- Refusals to score ----------


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda b, q: b["answers"].pop(q), "expected 30 samples"),
        (lambda b, q: b["answers"][q].pop(), "expected 30 samples"),
        (
            lambda b, q: b["answers"][q].__setitem__(0, {"option": "Z"}),
            "unknown option",
        ),
        (
            lambda b, q: b["answers"][q].__setitem__(0, {"option": "AB"}),
            "unknown option",
        ),
        (lambda b, q: b["answers"][q].__setitem__(0, {}), "needs one of"),
        (
            lambda b, q: b["answers"][q].__setitem__(
                0, {"option": "A", "refusal": True}
            ),
            "needs one of",
        ),
        (lambda b, q: b.__setitem__("benchmark_id", "nope"), "unknown benchmark"),
    ],
)
def test_malformed_bundles_are_refused(mutate, message):
    bundle = _bundle()
    mutate(bundle, next(iter(bundle["answers"])))
    with pytest.raises(api.BundleError, match=message):
        api.score_bundle(
            bundle, submission_id=1, benchmarks=BENCH, answer_key=_fake_key
        )


def test_practice_runs_are_never_scored():
    with pytest.raises(api.BundleError, match="practice"):
        api.score_bundle(
            _bundle("practice-v1"),
            submission_id=1,
            benchmarks=BENCH,
            answer_key=_fake_key,
        )


def test_missing_answer_key_is_our_failure_not_a_rejection():
    with pytest.raises(api.AnswerKeyUnavailable):
        api.score_bundle(
            _bundle(), submission_id=1, benchmarks=BENCH, answer_key=lambda _d: {}
        )


def test_gss_answers_come_from_public_baseline_runs():
    key = api.load_answer_key("gss")
    served = BENCH["datasets"]["gss"]["questions"]
    assert all(set(key[q["id"]]) == set(q["options"]) for q in served)


# ---------- Naming ----------


def test_provider_name_round_trips():
    provider = api_provider_name("Acme Research", "Ensemble Panel", "2.1 beta")
    assert " " not in provider
    assert display_provider_name(provider) == "Ensemble Panel 2.1 beta (Acme Research)"
    assert provider_framework(provider) == "external"
    assert not is_ensemble_provider(provider)
    assert is_ensemble_provider("ensemble/3-model-blend")


# ---------- Publishing ----------


def test_published_row_is_external_and_stays_out_of_findings_and_routing(tmp_path):
    from synthbench.publish import publish_leaderboard_data

    results = tmp_path / "results"
    results.mkdir()
    for path in (ROOT / "leaderboard-results").glob("gss_*.json"):
        if "random" in path.name or "majority" in path.name or "haiku-5.5" in path.name:
            shutil.copy(path, results)
    before = publish_leaderboard_data(
        results, tmp_path / "a.json", routing_output=tmp_path / "ar.json"
    )
    scored = api.score_bundle(
        _bundle("index-v1"), submission_id=9, benchmarks=BENCH, answer_key=_fake_key
    )
    for stem, data in scored.items():
        if data["config"]["dataset"] == "gss":
            (results / f"{stem}.json").write_text(json.dumps(data))
    after = publish_leaderboard_data(
        results, tmp_path / "b.json", routing_output=tmp_path / "br.json"
    )

    a, b = json.loads(before.read_text()), json.loads(after.read_text())
    (row,) = [e for e in b["entries"] if e["framework"] == "external"]
    assert row["model"] == "Acme Panel 2.1 (Acme Research)"
    assert row["provider_id"] == "api"
    assert row["submission"]["organization"] == "Acme Research"
    assert row["cost_usd"] is None and row["latency_p50_seconds"] is None
    assert not row["is_ensemble"] and not row["is_baseline"]
    assert len(b["entries"]) == len(a["entries"]) + 1
    assert a["findings"] == b["findings"]
    assert "Acme" not in (tmp_path / "br.json").read_text()


# ---------- Pipeline script ----------


@pytest.fixture
def score_script(monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "score_api_run", ROOT / "scripts" / "score-api-run.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "load_answer_key", _fake_key)
    return module


def test_script_writes_results_outcome_and_review(tmp_path, score_script):
    bundle = _bundle()
    bundle["metadata"]["method"] = "Ping @someone\n\n# Heading\n``` [x](http://evil)"
    src = tmp_path / "bundle.json"
    src.write_text(json.dumps(bundle))
    assert score_script.main(src, "42", tmp_path / "out") == 0
    outcome = json.loads((tmp_path / "out" / "outcome.json").read_text())
    assert outcome["ok"] is True
    assert outcome["title"] == "Submission 42: Acme Panel 2.1 (Acme Research)"
    assert outcome["results"][0]["dataset"] == "opinionsqa"
    assert "sps_private" not in outcome["results"][0]
    assert len(list((tmp_path / "out" / "results").glob("*.json"))) == 1
    review = (tmp_path / "out" / "review.md").read_text()
    assert "private@example.com" not in review
    # Partner text only ever appears inside the indented code block.
    assert all(ln.startswith("    ") for ln in review.splitlines() if "@someone" in ln)


def test_script_rejects_uniform_garbage(tmp_path, score_script):
    bundle = _bundle()
    for qid, q in _questions("opinionsqa-100-v1").items():
        k = len(q["options"])
        bundle["answers"][qid] = [
            {"option": api.OPTION_LETTERS[i % k], "raw_text": "x"} for i in range(30)
        ]
    src = tmp_path / "bundle.json"
    src.write_text(json.dumps(bundle))
    assert score_script.main(src, "42", tmp_path / "out") == 0
    outcome = json.loads((tmp_path / "out" / "outcome.json").read_text())
    assert outcome["ok"] is False and outcome["rejection_reason"]


def test_status_updates_carry_what_the_partner_needs():
    spec = importlib.util.spec_from_file_location(
        "update_submission", ROOT / "scripts" / "update-submission.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    outcome = {"results": [{"run": "api_x"}], "rejection_reason": "too short"}
    review = module.build_patch("in_review", outcome, review_url="https://pr")
    assert review["leaderboard_entry_id"] == "api_x"
    assert review["review_url"] == "https://pr"
    assert module.build_patch("rejected", outcome)["rejection_reason"] == "too short"
    declined = module.build_patch("rejected", reason="Declined in review.")
    assert declined["rejection_reason"] == "Declined in review."
    with pytest.raises(SystemExit):
        module.main(["1&status=eq.x", "published"])


def test_third_party_systems_never_change_our_findings():
    from synthbench.findings import build_findings, load_valid_results

    results, excluded = load_valid_results(ROOT / "leaderboard-results")
    before = build_findings(results, excluded)
    # A perfect partner on every dataset would otherwise be our "best single model".
    for source in [r for r in results if r["config"]["provider"] == "random-baseline"]:
        fake = json.loads(json.dumps(source))
        fake["config"]["provider"] = "api/Acme/Panel@1"
        for q in fake["per_question"]:
            if q.get("human_distribution"):
                q["model_distribution"] = dict(q["human_distribution"])
        results.append(fake)
    assert build_findings(results, excluded) == before


def test_refreshing_the_findings_block_touches_nothing_else():
    spec = importlib.util.spec_from_file_location(
        "generate_findings_md", ROOT / "scripts" / "generate-findings-md.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    text = (ROOT / "site/src/data/leaderboard.json").read_text()
    data = json.loads(text)
    assert mod.replace_findings_block(text, data["findings"]) == text
    changed = {**data["findings"], "sps_convention": "changed"}
    updated = json.loads(mod.replace_findings_block(text, changed))
    assert updated == {**data, "findings": changed}
