"""Canonical config ID parsing for the run explorer.

Turns raw provider strings like
``althing/openrouter/anthropic/claude-haiku-4-5 t=0.85 tpl=current``
into a structured record (framework / base_provider / model / knobs) and a
stable slug ``framework--model--t<temp>--tpl<name>[--eff<level>]--<hash8>``
suitable for use as a URL path segment (the ``eff`` segment appears only
when the run set a reasoning-effort level).

Hash collisions are unlikely but protected against by including every
distinguishing field (dataset, samples_per_question, question_set_hash,
full knob map) in the hashed canonical JSON — so two runs that differ only
in a field the human-readable slug drops still land on different IDs.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

BASELINE_SUFFIX = "-baseline"

# Path components that name a vendor but use a non-canonical label.
# E.g. ``raw-gemini/...`` refers to Google; ``openrouter/meta-llama/...``
# means Meta. Normalizing here keeps the base_provider field canonical so
# downstream dedup/grouping treats them as one vendor.
_BASE_VENDOR_NORMALIZE: dict[str, str] = {
    "gemini": "google",
    "meta-llama": "meta",
}

# Model-name prefix → canonical vendor. Used to infer base_provider when the
# path itself doesn't carry a vendor segment (e.g. ``althing/claude-...``).
_MODEL_VENDOR_PREFIXES: tuple[tuple[str, str], ...] = (
    ("claude-", "anthropic"),
    ("gemini-", "google"),
    ("gpt-", "openai"),
    ("llama-", "meta"),
)

# Version-date suffixes appended to model aliases.
#   Anthropic-style: ``-YYYYMMDD`` (8 digits) → ``claude-haiku-4-5-20251001``
#   OpenAI-style:    ``-YYYY-MM-DD``           → ``gpt-4o-mini-2024-07-18``
# These identify the same weights as the alias form. Stripping them in the
# config_id path collapses the dated and undated variants into one group on
# /explore and the leaderboard. Check the longer (OpenAI) pattern first so
# ``gpt-X-2024-07-18`` is not misread as an 8-digit suffix.
_OPENAI_DATE_SUFFIX = re.compile(r"-\d{4}-\d{2}-\d{2}$")
_ANTHROPIC_DATE_SUFFIX = re.compile(r"-\d{8}$")


def canonical_model(model: str) -> str:
    """Strip trailing version-date suffixes from a model name.

    ``claude-haiku-4-5-20251001`` → ``claude-haiku-4-5``
    ``gpt-4o-mini-2024-07-18``    → ``gpt-4o-mini``

    Models without a recognized date suffix pass through unchanged. The
    function is idempotent: running it twice yields the same result.
    """
    if not model:
        return model
    stripped = _OPENAI_DATE_SUFFIX.sub("", model)
    if stripped != model:
        return stripped
    return _ANTHROPIC_DATE_SUFFIX.sub("", model)


@dataclass(frozen=True)
class ParsedConfig:
    """Structured breakdown of a provider string + run config."""

    framework: str
    base_provider: str | None
    model: str
    knobs: dict[str, str] = field(default_factory=dict)

    def as_canonical_dict(self) -> dict[str, Any]:
        """Return a dict with stable key ordering for hashing."""
        return {
            "framework": self.framework,
            "base_provider": self.base_provider,
            "model": self.model,
            "knobs": dict(sorted(self.knobs.items())),
        }


def _split_provider_and_knobs(provider: str) -> tuple[str, list[str]]:
    """Split the whitespace-separated provider/knob form.

    ``althing/.../claude-haiku-4-5 t=0.85 tpl=current`` →
    (``althing/.../claude-haiku-4-5``, [``t=0.85``, ``tpl=current``]).
    """
    tokens = provider.strip().split()
    if not tokens:
        return "", []
    return tokens[0], tokens[1:]


def _parse_knob_tokens(tokens: list[str]) -> dict[str, str]:
    """Turn ``[``t=0.85``, ``tpl=current``]`` into a dict."""
    knobs: dict[str, str] = {}
    for tok in tokens:
        if "=" not in tok:
            continue
        key, value = tok.split("=", 1)
        key = key.strip()
        value = value.strip()
        if key:
            knobs[key] = value
    return knobs


def _normalize_base_vendor(vendor: str | None) -> str | None:
    """Map aliased vendor labels to their canonical name (gemini → google)."""
    if vendor is None:
        return None
    return _BASE_VENDOR_NORMALIZE.get(vendor, vendor)


def _infer_vendor_from_model(model: str) -> str | None:
    """Guess the vendor from a model name prefix (claude-* → anthropic, …).

    Returns ``None`` for names that don't match a known family (baselines,
    ensemble blends, bespoke identifiers).
    """
    lower = model.lower()
    for prefix, vendor in _MODEL_VENDOR_PREFIXES:
        if lower.startswith(prefix):
            return vendor
    return None


def _parse_path(path: str) -> tuple[str, str | None, str]:
    """Parse the slash-separated path component into (framework, base, model).

    Recognizes these shapes:
        random-baseline                         → ("baseline", None, "random-baseline")
        raw-anthropic/claude-haiku-4-5          → ("raw", "anthropic", "claude-haiku-4-5")
        raw-gemini/gemini-2.5-flash-lite        → ("raw", "google", "gemini-2.5-flash-lite")
        ensemble/3-model-blend                  → ("ensemble", None, "3-model-blend")
        althing/claude-haiku-4-5-20251001    → ("althing", "anthropic", "claude-haiku-4-5-20251001")
        althing/gemini-2.5-flash-lite        → ("althing", "google", "gemini-2.5-flash-lite")
        openrouter/openai/gpt-4o-mini           → ("raw", "openai", "gpt-4o-mini")
        althing/openrouter/anthropic/claude-haiku-4-5
                                                → ("althing", "anthropic", "claude-haiku-4-5")

    OpenRouter is a gateway, not a framework — paths that lead with
    ``openrouter/`` collapse to ``framework=raw`` so the same model reached
    via the gateway vs a direct call dedupes on ``base_provider``/``model``.
    """
    path = path.strip()
    if not path:
        return "unknown", None, "unknown"

    if path.endswith(BASELINE_SUFFIX) and "/" not in path:
        return "baseline", None, path

    parts = path.split("/")
    n = len(parts)

    if n == 1:
        return "raw", None, parts[0]

    first = parts[0]

    if first.startswith("raw-"):
        return "raw", _normalize_base_vendor(first[4:]), parts[-1]

    if first == "openrouter":
        if n >= 3:
            return "raw", _normalize_base_vendor(parts[-2]), parts[-1]
        # openrouter/<model> — no explicit vendor segment, infer from model.
        model = parts[1]
        return "raw", _infer_vendor_from_model(model), model

    if n == 2:
        model = parts[1]
        return first, _infer_vendor_from_model(model), model

    if n == 3:
        return first, _normalize_base_vendor(parts[1]), parts[2]

    # n >= 4 — treat middle segments as a sub-framework we don't surface,
    # take the last two as (base, model).
    return first, _normalize_base_vendor(parts[-2]), parts[-1]


def parse_provider(provider: str) -> ParsedConfig:
    """Parse a provider string into a structured ParsedConfig.

    Whitespace-tolerant. Unknown shapes degrade gracefully to framework='raw'.
    """
    head, knob_tokens = _split_provider_and_knobs(provider)
    framework, base, model = _parse_path(head)
    knobs = _parse_knob_tokens(knob_tokens)
    return ParsedConfig(
        framework=framework,
        base_provider=base,
        model=model,
        knobs=knobs,
    )


def _runnable_model_slug(head: str) -> str:
    """Build an OpenRouter-runnable ``<vendor>/<model>`` slug from a raw path.

    Unlike :func:`parse_provider`'s ``base_provider`` (which canonicalizes
    vendors for dedup — ``meta-llama`` → ``meta``), this preserves the on-path
    vendor verbatim for gateway routes so the slug stays a valid OpenRouter
    model id, and keeps the model segment verbatim (version dates intact) so it
    can be piped straight to the gateway:

        openrouter/google/gemini-2.5-flash-lite          → google/gemini-2.5-flash-lite
        openrouter/meta-llama/llama-3.3-70b-instruct      → meta-llama/llama-3.3-70b-instruct
        althing/openrouter/anthropic/claude-haiku-4-5  → anthropic/claude-haiku-4-5
        althing/gemini-2.5-flash-lite                  → google/gemini-2.5-flash-lite
        raw-anthropic/claude-haiku-4-5-20251001           → anthropic/claude-haiku-4-5-20251001
        raw-gemini/gemini-2.5-flash-lite                  → google/gemini-2.5-flash-lite
        ensemble/3-model-blend                            → 3-model-blend
        random-baseline                                   → random-baseline
    """
    head = head.strip()
    if not head:
        return "unknown"
    if head.endswith(BASELINE_SUFFIX) and "/" not in head:
        return head

    parts = head.split("/")
    # Drop a leading runner segment that isn't part of the model id.
    # ("synthpanel" is the pre-rename id of the althing runner, present in
    # historical config ids; "api" marks systems submitted through the scoring
    # API: not runnable, but "<organization>/<system>" still identifies them.)
    if parts and parts[0] in ("althing", "synthpanel", "ensemble", "api"):
        parts = parts[1:]
    # Drop an OpenRouter gateway hop — the remaining segments ARE the slug.
    if parts and parts[0] == "openrouter":
        parts = parts[1:]

    if parts and parts[0].startswith("raw-"):
        # Direct vendor API (e.g. raw-gemini/...): map to the OpenRouter author.
        raw_vendor = parts[0][len("raw-") :]
        parts = [_normalize_base_vendor(raw_vendor) or raw_vendor, *parts[1:]]
    elif len(parts) == 1:
        # Bare model with no vendor segment — infer the OpenRouter author so the
        # slug is pipeable (e.g. gemini-2.5-flash-lite → google/...).
        vendor = _infer_vendor_from_model(parts[0])
        if vendor:
            parts = [vendor, *parts]

    return "/".join(p for p in parts if p) or head


def runnable_ids(provider: str) -> tuple[str, str]:
    """Derive machine-runnable ``(provider_id, model_id)`` from a provider string.

    These are the runnable counterparts to the human-facing display labels:

    - ``provider_id`` — the execution framework/runner taxonomy from
      :func:`parse_provider` (``raw`` / ``althing`` / ``ensemble`` /
      ``baseline``). Tells a consumer whether a score reflects a raw model, the
      Althing product layer, an ensemble, or a statistical baseline.
    - ``model_id`` — an OpenRouter-runnable ``<vendor>/<model>`` slug a consumer
      can pipe straight to the gateway without parsing display names. See
      :func:`_runnable_model_slug` for the exact derivation per shape.

    Hyperparameter knobs (``t=``, ``tpl=``, ``profile=``) are stripped.
    """
    head, _ = _split_provider_and_knobs(provider)
    framework, _base, _model = _parse_path(head)
    return framework, _runnable_model_slug(head)


_SLUG_UNSAFE = re.compile(r"[^a-z0-9.\-]+")


def _slugify(value: str) -> str:
    """Lowercase and strip characters that would break a URL segment.

    Preserves dots for version numbers (``t=0.85`` → ``t0.85``).
    """
    out = _SLUG_UNSAFE.sub("-", value.lower())
    return out.strip("-")


def _format_temperature(temp: str | float | int | None) -> str:
    """Render the temperature portion of the slug.

    ``0.85 → 't0.85'``, ``1.0 → 't1.0'``, ``None → 'tdefault'``.
    """
    if temp is None or temp == "":
        return "tdefault"
    if isinstance(temp, (int, float)):
        return f"t{temp}"
    return f"t{temp}"


def _format_template(tpl: str | None) -> str:
    if not tpl:
        return "tplcurrent"
    return f"tpl{_slugify(tpl)}"


def _hash_canonical(payload: dict[str, Any]) -> str:
    """Stable 8-char hex hash over a canonical JSON dump."""
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:8]


def _format_effort(effort: str | None) -> str:
    """Render the reasoning-effort portion of the slug.

    ``'high' → 'effhigh'``. Returns ``""`` when effort is absent — the
    segment is omitted entirely so pre-effort config_ids keep their exact
    historical slug shape (and hash, see :func:`build_config_id`).
    """
    if not effort:
        return ""
    return f"eff{_slugify(str(effort))}"


def build_config_id(
    provider: str,
    *,
    dataset: str | None = None,
    temperature: float | None = None,
    template: str | None = None,
    effort: str | None = None,
    samples_per_question: int | None = None,
    question_set_hash: str | None = None,
    extra_knobs: dict[str, Any] | None = None,
) -> tuple[str, ParsedConfig]:
    """Return (config_id_slug, parsed) for a run.

    Accepts structured fields extracted from the result file's ``config``
    block. Values passed explicitly override knobs parsed from the provider
    string (e.g. ``t=0.85`` vs the real ``config.temperature``).

    ``effort`` (reasoning effort: low/medium/high) is additive-only: when
    absent it contributes nothing to the hash payload or the slug, so every
    config_id minted before the effort dimension existed is unchanged.
    """
    parsed = parse_provider(provider)
    canon_model = canonical_model(parsed.model)

    # Normalize template: drop path + extension
    tpl_norm = None
    if template:
        tpl_norm = (
            Path(template).stem
            if ("/" in template or template.endswith(".md"))
            else template
        )
    elif "tpl" in parsed.knobs:
        tpl_norm = parsed.knobs["tpl"]

    # Temperature: prefer explicit config value over knob string
    temp_val: float | str | None = temperature
    if temp_val is None and "t" in parsed.knobs:
        try:
            temp_val = float(parsed.knobs["t"])
        except ValueError:
            temp_val = parsed.knobs["t"]

    # Reasoning effort: prefer explicit config value over knob string.
    # Absent effort adds NO knob — pre-effort runs must hash identically.
    effort_val: str | None = effort
    if effort_val is None and "effort" in parsed.knobs:
        effort_val = parsed.knobs["effort"]

    # Canonicalize the full knob map for the hash
    canonical_knobs: dict[str, Any] = dict(parsed.knobs)
    if temp_val is not None:
        canonical_knobs["t"] = temp_val
    if tpl_norm is not None:
        canonical_knobs["tpl"] = tpl_norm
    if effort_val is not None:
        canonical_knobs["effort"] = effort_val
    if extra_knobs:
        canonical_knobs.update(extra_knobs)

    hash_payload: dict[str, Any] = {
        "framework": parsed.framework,
        "base_provider": parsed.base_provider,
        "model": canon_model,
        "knobs": {k: canonical_knobs[k] for k in sorted(canonical_knobs)},
    }
    if dataset is not None:
        hash_payload["dataset"] = dataset
    if samples_per_question is not None:
        hash_payload["samples_per_question"] = samples_per_question
    if question_set_hash is not None:
        hash_payload["question_set_hash"] = question_set_hash

    hash8 = _hash_canonical(hash_payload)

    slug_model = _slugify(canon_model)
    slug_framework = _slugify(parsed.framework)
    temp_part = _format_temperature(temp_val)
    tpl_part = _format_template(tpl_norm)
    effort_part = _format_effort(effort_val)

    parts = [slug_framework, slug_model, temp_part, tpl_part]
    if effort_part:
        parts.append(effort_part)
    parts.append(hash8)
    slug = "--".join(parts)

    # Refresh parsed.knobs to include normalized t/tpl for downstream callers
    resolved_knobs: dict[str, str] = dict(parsed.knobs)
    if temp_val is not None:
        resolved_knobs["t"] = str(temp_val)
    if tpl_norm is not None:
        resolved_knobs["tpl"] = tpl_norm
    if effort_val is not None:
        resolved_knobs["effort"] = effort_val

    return slug, ParsedConfig(
        framework=parsed.framework,
        base_provider=parsed.base_provider,
        model=canon_model,
        knobs=resolved_knobs,
    )
