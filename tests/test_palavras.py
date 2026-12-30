"""TEM-S-010: Decision Ladder features, training and fail-closed routing."""

from __future__ import annotations

import json

import duckdb
import pytest

from tempo_data.palavras.features import (
    Priors,
    build_dataset,
    parse_session,
    tier_of,
    write_labeled_sessions,
)
from tempo_data.palavras.model import auc, fit_logistic, logit, sigmoid
from tempo_data.palavras.router import load_model, load_sessions, route, train


def _row(i: int, outcome: str, model: str, directory: str, title: str = "add feature") -> dict:
    return {
        "record_id": f"r{i:04d}",
        "timestamp_utc": f"2026-01-01T{i // 3600:02d}:{i // 60 % 60:02d}:{i % 60:02d}Z",
        "model": model,
        "content_redacted": (
            f"dir={directory} outcome={outcome} title={title}\n[PROMPT] do the thing\nmore"
        ),
    }


def _rows() -> list[dict]:
    rows = []
    for i in range(600):
        hard = i % 4 == 0
        model = "x/big-pro" if i % 5 == 0 else "x/small-flash"
        outcome = "failed" if hard and i % 8 == 0 else "succeeded"
        rows.append(_row(i, outcome, model, "hard" if hard else "easy"))
    return rows


def _gold(tmp_path, rows):
    path = tmp_path / "session_signals.parquet"
    src = tmp_path / "rows.json"
    src.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    duckdb.sql(f"COPY (SELECT * FROM read_json_auto('{src}')) TO '{path}' (FORMAT PARQUET)")
    return path


def _route(model, **kw):
    base = {"repo": "tempo", "task_id": "t1", "title": "add feature", "directory": "easy"}
    return route(model, **{**base, **kw})


def test_parse_session_keeps_prompt_and_drops_unlabeled():
    s = parse_session(_row(1, "failed", '{"id":"m-flash","providerID":"p"}', "/repo"))
    assert (s.success, s.model, s.directory) == (0, "p/m-flash", "/repo")
    assert s.prompt == "do the thing\nmore"
    assert parse_session(_row(2, "interrupted", "m", "d")) is None
    assert parse_session({"content_redacted": "free text"}) is None


def test_labeled_gold_keeps_painless_sessions(tmp_path):
    painless = {**_row(1, "succeeded", "mtplx/qwen", "d"), "pain_score": 0.0}
    painful = {**_row(2, "failed", "m", "d"), "pain_score": 1.0}
    unlabeled = [
        {**_row(3, "interrupted", "m", "d"), "pain_score": 1.0},
        {**_row(4, "succeeded", "m", "d"), "content_redacted": "free text", "pain_score": 0.0},
    ]
    silver = _gold(tmp_path, [painless, painful, *unlabeled])
    dest = tmp_path / "labeled_sessions.parquet"
    with duckdb.connect() as conn:
        write_labeled_sessions(conn, silver, dest)
    assert [s.success for s in load_sessions(dest)] == [1, 0]


def test_tiers():
    assert tier_of("mtplx/qwen") == "local_capoeira"
    assert tier_of("p/deepseek-flash-free") == "cheap_frontier"
    assert tier_of("claude") == "strong_frontier"


def test_priors_only_see_earlier_sessions():
    first = parse_session(_row(1, "failed", "m-flash", "d"))
    xs, ys, priors = build_dataset([first])
    assert ys == [0]
    assert xs[0][-2] == 0.5  # no history yet, so the failure it records is not visible
    assert priors.failed == 1


def test_logistic_separates_and_auc():
    xs = [[float(i)] for i in range(20)]
    ys = [int(i >= 10) for i in range(20)]
    w = fit_logistic(xs, ys, l2=0.1)
    probs = [sigmoid(logit(w, x)) for x in xs]
    assert auc(probs, ys) == 1.0
    assert auc(probs, [1] * 20) is None


def test_train_is_reproducible_and_routes(tmp_path):
    sessions = load_sessions(_gold(tmp_path, _rows()))
    model = train(sessions)
    assert model["classifier_version"] == train(sessions)["classifier_version"]
    assert model["split"] == {"train": 360, "calibration": 120, "test": 120}
    decision = _route(model)
    assert decision["model_tier"] == "cheap_frontier"
    assert decision["fallback_triggered"] is False
    assert decision["classifier_version"] == model["classifier_version"]


def test_local_tier_needs_enough_history(tmp_path):
    rows = _rows() + [_row(700 + i, "succeeded", "mtplx/qwen", "easy") for i in range(20)]
    model = train(load_sessions(_gold(tmp_path, rows)))
    assert _route(model)["model_tier"] != "local_capoeira"


def test_fallback_is_cheap_and_human_below_floor(tmp_path):
    model = train(load_sessions(_gold(tmp_path, _rows())))
    low = _route({**model, "threshold": 0.999999})
    assert (low["model_tier"], low["fallback_reason"]) == (
        "cheap_frontier",
        "confidence_below_threshold",
    )
    floor = _route({**model, "threshold": 0.999999, "human_floor": 0.9999999})
    assert floor["model_tier"] == "human_escalate"
    none = _route({**model, "threshold": None})
    assert none["fallback_reason"] == "calibration_insufficient"


def test_missing_or_invalid_model_falls_back(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    for path in (None, tmp_path / "absent.json", bad):
        decision = _route(load_model(path))
        assert decision["model_tier"] == "cheap_frontier"
        assert decision["fallback_reason"] == "no_usable_model"


def test_train_refuses_small_samples():
    with pytest.raises(ValueError, match="at least"):
        train([])


def test_unknown_directory_uses_global_rate():
    priors = Priors(total=10, failed=2)
    assert priors.rate(priors.dirs, "new") == pytest.approx(0.2)
