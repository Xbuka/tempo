"""Intent Metrics 3 and 4 rollups and ``control_band_event/1`` emission.

Unmeasured values stay ``None``; quota of different kinds is never summed.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb

from tempo_data.verify_common import validate_payload

SCHEMA = "control_band_event.schema.json"
WINDOW_DAYS = 30
_COLUMNS = (
    "repo",
    "workflow",
    "attempt",
    "verdict",
    "acceptance_command",
    "finished_at",
    "owner_interventions",
    "quota_units",
    "quota_kind",
)


def load_records(parquet_path: Path) -> list[dict[str, Any]]:
    """Read Gold run records; columns missing from older Gold read as ``None``."""
    if not parquet_path.is_file():
        return []
    with duckdb.connect() as conn:
        result = conn.execute("SELECT * FROM read_parquet(?)", [str(parquet_path)])
        names = [d[0] for d in result.description]
        rows = [dict(zip(names, row, strict=True)) for row in result.fetchall()]
    return [{column: row.get(column) for column in _COLUMNS} for row in rows]


def _per_verified(records: list[dict[str, Any]], field: str) -> float | None:
    measured = [r for r in records if r[field] is not None]
    verified = sum(r["verdict"] == "pass" for r in measured)
    return round(sum(r[field] for r in measured) / verified, 6) if verified else None


def _coverage(records: list[dict[str, Any]], field: str, total: int) -> dict[str, Any]:
    return {
        "value": _per_verified(records, field),
        "measured_records": sum(r[field] is not None for r in records),
        "total_records": total,
    }


def _quota_kinds(records: list[dict[str, Any]]) -> list[str]:
    return sorted({r["quota_kind"] for r in records if r["quota_units"] is not None})


def rollup_intent_metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(records)
    return {
        "owner_interventions_per_verified_change": _coverage(records, "owner_interventions", total),
        "quota_per_verified_change": {
            kind: _coverage([r for r in records if r["quota_kind"] == kind], "quota_units", total)
            for kind in _quota_kinds(records)
        },
    }


def _ci_failure_rate(records: list[dict[str, Any]]) -> float | None:
    first = [r for r in records if r["workflow"] == "ci" and r["attempt"] == 1]
    return sum(r["verdict"] != "pass" for r in first) / len(first) if first else None


def _recurrence_rate(records: list[dict[str, Any]]) -> float | None:
    if not records:
        return None
    failed: dict[tuple[str, str], int] = {}
    for r in records:
        if r["verdict"] != "pass":
            key = (r["repo"], r["acceptance_command"])
            failed[key] = failed.get(key, 0) + 1
    total = sum(failed.values())
    return sum(c > 1 for c in failed.values()) / total if total else 0.0


def _series(
    records: list[dict[str, Any]], now: datetime, measure
) -> tuple[list[float], float | None]:
    """Daily values in the window: earlier days are the baseline, the latest is current."""
    start = (now - timedelta(days=WINDOW_DAYS)).strftime("%Y-%m-%d")
    end = now.strftime("%Y-%m-%d")
    days: dict[str, list[dict[str, Any]]] = {}
    for r in records:
        day = str(r["finished_at"] or "")[:10]
        if start <= day <= end:
            days.setdefault(day, []).append(r)
    values = [v for day in sorted(days) if (v := measure(days[day])) is not None]
    return (values[:-1], values[-1]) if values else ([], None)


def observations_from_records(
    records: list[dict[str, Any]], now: datetime | None = None
) -> dict[str, tuple[list[float], float | None]]:
    now = now or datetime.now(UTC)
    observations = {
        "ci_test_failure_rate": _series(records, now, _ci_failure_rate),
        "defect_recurrence_rate": _series(records, now, _recurrence_rate),
        "owner_interventions_per_verified_change": _series(
            records, now, lambda day: _per_verified(day, "owner_interventions")
        ),
    }
    kinds = _quota_kinds(records)
    for kind in kinds:
        observations[f"quota_per_verified_change/{kind}"] = _series(
            [r for r in records if r["quota_kind"] == kind],
            now,
            lambda day: _per_verified(day, "quota_units"),
        )
    if not kinds:
        observations["quota_per_verified_change"] = ([], None)
    return observations


def build_events(bands_eval: dict[str, Any], detected_at: str) -> list[dict[str, Any]]:
    """One schema-checked ``control_band_event/1`` per evaluated series."""
    events = []
    for result in bands_eval["metrics"]:
        metric, _, kind = result["metric"].partition("/")
        window = f"rolling_{WINDOW_DAYS}d" + (f"/{kind}" if kind else "")
        seed = f"{metric}|{window}|{result['current']}|{detected_at}"
        digest = hashlib.sha256(seed.encode()).hexdigest()[:16]
        incident = result["tier"] == "3sigma"
        event = {
            "schema_version": "control_band_event/1",
            "event_id": f"cbe-{digest}",
            "policy_version": "bands/1",
            "metric": metric,
            "window": window,
            "sample_size": result["sample_size"],
            "mean": result["mean"],
            "stddev": result["stddev"],
            "current": result["current"],
            "z_score": result["z_score"],
            "tier": result["tier"],
            "action": result["action"],
            "incident_to_eval_required": incident,
            "incident_to_eval_id": f"incident-{digest}" if incident else None,
            "detected_at": detected_at,
        }
        validate_payload(SCHEMA, event)
        events.append(event)
    return events


def write_events(events: list[dict[str, Any]], out_dir: Path) -> None:
    """Write this run's events and append new 3 sigma ones to the regression queue."""
    out_dir.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(e, sort_keys=True) + "\n" for e in events]
    (out_dir / "control_band_events.jsonl").write_text("".join(lines), encoding="utf-8")
    queue = out_dir / "incident_queue.jsonl"
    known = queue.read_text(encoding="utf-8") if queue.is_file() else ""
    with queue.open("a", encoding="utf-8") as handle:
        for event, line in zip(events, lines, strict=True):
            if event["incident_to_eval_id"] and event["incident_to_eval_id"] not in known:
                handle.write(line)
