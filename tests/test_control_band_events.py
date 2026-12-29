"""TEM-S-011: directional bands, control_band_event/1 and Intent Metrics 3 and 4."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from tempo_data.control_band_events import (
    build_events,
    observations_from_records,
    rollup_intent_metrics,
    write_events,
)
from tempo_data.control_bands import DEFAULT_BANDS, evaluate_all_bands, evaluate_series
from tempo_data.run_record_connectors import ingest_run_records
from tempo_data.verify_common import schema_dir

NOW = datetime(2026, 12, 29, tzinfo=UTC)
AT = "2026-12-29T00:00:00Z"


def record(day: int, **over) -> dict:
    return {
        "repo": "tempo",
        "workflow": "local",
        "attempt": 1,
        "verdict": "pass",
        "acceptance_command": "pytest",
        "finished_at": f"2026-12-{day:02d}T00:00:00Z",
        "owner_interventions": None,
        "quota_units": None,
        "quota_kind": None,
        **over,
    }


def test_only_a_rise_is_an_incident() -> None:
    history = [10.0, 11.0, 9.0, 10.0]
    for metric in (m["name"] for m in DEFAULT_BANDS["metrics"]):
        assert evaluate_series(metric, history, 0.0)["tier"] == "within_band"
        assert evaluate_series(metric, history, 20.0)["tier"] == "3sigma"
    assert evaluate_series("ci_test_failure_rate", [1.0, 1.0], 0.0)["tier"] == "within_band"
    assert len(DEFAULT_BANDS["metrics"]) == 5


def test_unmeasured_stays_missing() -> None:
    records = [record(1), record(2, verdict="fail")]
    rollup = rollup_intent_metrics(records)
    assert rollup["owner_interventions_per_verified_change"]["value"] is None
    assert rollup["quota_per_verified_change"] == {}
    observations = observations_from_records(records, NOW)
    events = build_events(evaluate_all_bands(observations), AT)
    quota = next(e for e in events if e["metric"] == "quota_per_verified_change")
    assert quota["current"] is None and quota["tier"] == "insufficient_data"


def test_quota_kinds_are_not_summed() -> None:
    records = [
        record(1, quota_units=4.0, quota_kind="subscription", owner_interventions=2),
        record(1, quota_units=6.0, quota_kind="local_zero", owner_interventions=0),
        record(1, verdict="fail", quota_units=2.0, quota_kind="subscription"),
    ]
    rollup = rollup_intent_metrics(records)
    assert rollup["quota_per_verified_change"]["subscription"]["value"] == 6.0
    assert rollup["quota_per_verified_change"]["local_zero"]["value"] == 6.0
    assert rollup["owner_interventions_per_verified_change"]["value"] == 1.0


def test_three_sigma_event_is_queued_once(tmp_path: Path) -> None:
    records = [record(d, owner_interventions=n) for d, n in ((1, 1), (2, 2), (3, 1), (4, 2))]
    records.append(record(5, owner_interventions=9))
    events = build_events(evaluate_all_bands(observations_from_records(records, NOW)), AT)
    incident = next(e for e in events if e["tier"] == "3sigma")
    assert incident["metric"] == "owner_interventions_per_verified_change"
    assert incident["incident_to_eval_id"]
    write_events(events, tmp_path)
    write_events(events, tmp_path)
    assert len((tmp_path / "incident_queue.jsonl").read_text().splitlines()) == 1


def test_gold_rows_keep_the_new_fields(tmp_path: Path) -> None:
    payload = {
        "schema_version": "run_record/1",
        "record_id": "run-abcdef0-1",
        "repo": "tempo",
        "sha": "abcdef0",
        "workflow": "local",
        "attempt": 1,
        "agent": "hkit",
        "provider": "none",
        "model": "none",
        "started_at": AT,
        "finished_at": AT,
        "cost": {
            "tokens_in": 0,
            "tokens_out": 0,
            "usd": 0,
            "quota_units": 3,
            "quota_kind": "subscription",
        },
        "owner_interventions": 1,
        "acceptance": {"command": "pytest", "exit_code": 0, "sha256": "a" * 64},
        "verdict": "pass",
        "artifacts": [],
    }
    (tmp_path / "r.json").write_text(json.dumps(payload))
    gold: list = []
    ingest_run_records(tmp_path, None, [], [], gold, schema_dir() / "run_record.schema.json")
    assert (gold[0].owner_interventions, gold[0].quota_units, gold[0].quota_kind) == (
        1,
        3.0,
        "subscription",
    )
