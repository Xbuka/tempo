"""Train the Decision Ladder from Gold and emit ``routing_decision/1`` payloads."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

import duckdb

from tempo_data.palavras.features import (
    FEATURES,
    Priors,
    Session,
    build_dataset,
    parse_session,
    tier_of,
    vector,
)
from tempo_data.palavras.model import (
    auc,
    bootstrap_ci,
    brier,
    fit_logistic,
    fit_platt,
    logit,
    sigmoid,
)
from tempo_data.verify_common import utc_now, validate_payload

MODEL_SCHEMA = "palavras_model/1"
TIERS = ("local_capoeira", "cheap_frontier", "strong_frontier")
MIN_SESSIONS = 200
MIN_TIER_SESSIONS = 100
HUMAN_FLOOR = 0.35
L2 = 1.0


def load_sessions(gold_signals: Path) -> list[Session]:
    """Read labeled sessions from the redacted Gold ``labeled_sessions`` table."""
    with duckdb.connect() as conn:
        cur = conn.execute(
            "SELECT timestamp_utc, model, content_redacted FROM read_parquet(?) "
            "ORDER BY timestamp_utc, record_id",
            [str(gold_signals)],
        )
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]
    return [s for s in (parse_session(r) for r in rows) if s is not None]


def _pick_threshold(probs: Sequence[float], ys: Sequence[int], baseline: float) -> float | None:
    """Lowest threshold whose accepted sessions succeed at least as often as ``baseline``."""
    for step in range(50, 100):
        t = step / 100
        accepted = [y for p, y in zip(probs, ys, strict=True) if p >= t]
        if len(accepted) >= 30 and sum(accepted) / len(accepted) >= baseline:
            return t
    return None


def train(sessions: Sequence[Session]) -> dict[str, Any]:
    """Temporal 60/20/20 split: fit, calibrate and pick the threshold, then evaluate."""
    if len(sessions) < MIN_SESSIONS:
        raise ValueError(f"need at least {MIN_SESSIONS} labeled sessions, got {len(sessions)}")
    ordered = sorted(sessions, key=lambda s: s.timestamp)
    xs, ys, priors = build_dataset(ordered)
    a, b = int(len(xs) * 0.6), int(len(xs) * 0.8)
    weights = fit_logistic(xs[:a], ys[:a], l2=L2)
    platt = fit_platt([logit(weights, x) for x in xs[a:b]], ys[a:b])

    def prob(x: Sequence[float]) -> float:
        return sigmoid(platt[0] + platt[1] * logit(weights, x))

    cal_probs = [prob(x) for x in xs[a:b]]
    strong = [s.success for s in ordered[a:b] if tier_of(s.model) == "strong_frontier"]
    cal_y = ys[a:b]
    baseline = sum(strong) / len(strong) if len(strong) >= 30 else sum(cal_y) / len(cal_y)
    threshold = _pick_threshold(cal_probs, cal_y, baseline)

    test_probs = [prob(x) for x in xs[b:]]
    test_y = ys[b:]
    n = len(test_y)
    accepted = [i for i, p in enumerate(test_probs) if threshold is not None and p >= threshold]

    def sample(idx: list[int]) -> tuple[list[float], list[int]]:
        return [test_probs[i] for i in idx], [test_y[i] for i in idx]

    evaluation = {
        "n_test": n,
        "test_success_rate": sum(test_y) / n,
        "auc": auc(test_probs, test_y),
        "auc_ci95": bootstrap_ci(n, lambda idx: auc(*sample(idx))),
        "brier": brier(test_probs, test_y),
        "brier_ci95": bootstrap_ci(n, lambda idx: brier(*sample(idx))),
        "accepted": len(accepted),
        "accepted_success_rate": (
            sum(test_y[i] for i in accepted) / len(accepted) if accepted else None
        ),
        "accepted_success_ci95": bootstrap_ci(
            len(accepted), lambda idx: sum(test_y[accepted[i]] for i in idx) / len(idx)
        ),
        "baseline_success_rate": baseline,
    }
    counts = {t: 0 for t in TIERS}
    models: dict[str, dict[str, int]] = {t: {} for t in TIERS}
    for s in ordered:
        tier = tier_of(s.model)
        counts[tier] += 1
        models[tier][s.model] = models[tier].get(s.model, 0) + 1
    body = {
        "schema_version": MODEL_SCHEMA,
        "features": list(FEATURES),
        "weights": weights,
        "platt": platt,
        "threshold": threshold,
        "human_floor": HUMAN_FLOOR,
        "tier_counts": counts,
        "tier_models": {t: max(sorted(m), key=m.__getitem__) for t, m in models.items() if m},
        "priors": asdict(priors),
        "split": {"train": a, "calibration": b - a, "test": n},
        "evaluation": evaluation,
    }
    digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:12]
    body["classifier_version"] = f"palavras-lr-{digest}"
    return body


def load_model(path: Path | None) -> dict[str, Any] | None:
    """Return the model, or ``None`` when absent or unusable (the router then falls back)."""
    if path is None or not path.is_file():
        return None
    try:
        model = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    if model.get("schema_version") != MODEL_SCHEMA or model.get("features") != list(FEATURES):
        return None
    return model


def route(
    model: dict[str, Any] | None,
    *,
    repo: str,
    task_id: str,
    title: str,
    prompt: str = "",
    directory: str = "",
    traceparent: str | None = None,
) -> dict[str, Any]:
    """Pick the cheapest tier whose calibrated success probability clears the threshold.

    Fallback is ``cheap_frontier``, never ``local_capoeira``; below the human
    floor it escalates to the owner.
    """
    tier, confidence, threshold, reason = "cheap_frontier", 0.0, 1.0, None
    version = "none"
    selected = "unconfigured"
    if model is None:
        reason = "no_usable_model"
    else:
        version = model["classifier_version"]
        priors = Priors(**model["priors"])
        probs: dict[str, float] = {}
        for candidate in TIERS:
            name = model["tier_models"].get(candidate)
            if name is None or model["tier_counts"][candidate] < MIN_TIER_SESSIONS:
                continue
            x = vector(
                tier=candidate,
                model=name,
                directory=directory,
                title=title,
                prompt=prompt,
                priors=priors,
            )
            a, b = model["platt"]
            probs[candidate] = sigmoid(a + b * logit(model["weights"], x))
        confidence = max(probs.values(), default=0.0)
        if model["threshold"] is None:
            reason = "calibration_insufficient"
        else:
            threshold = model["threshold"]
            for candidate in TIERS:
                if probs.get(candidate, 0.0) >= threshold:
                    tier, confidence = candidate, probs[candidate]
                    break
            else:
                reason = "confidence_below_threshold"
                if probs and confidence < model["human_floor"]:
                    tier, reason = "human_escalate", "confidence_below_human_floor"
                else:
                    confidence = probs.get("cheap_frontier", confidence)
        selected = "owner" if tier == "human_escalate" else model["tier_models"].get(tier, selected)
    decision = {
        "schema_version": "routing_decision/1",
        "decision_id": str(uuid.uuid4()),
        "repo": repo,
        "task_id": task_id,
        "classifier_version": version,
        "model_tier": tier,
        "selected_model": selected,
        "confidence": round(confidence, 6),
        "threshold": threshold,
        "fallback_triggered": reason is not None,
        "fallback_reason": reason,
        "estimated_savings_pct": None,
        "traceparent": traceparent,
        "decided_at": utc_now(),
    }
    validate_payload("routing_decision.schema.json", decision)
    return decision
