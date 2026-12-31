"""Read-only Bronze connectors for ``run_record/1`` receipts and ``agentsview`` JSONL."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import jsonschema
from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from tempo_data.medallion import QuarantineRecord, SilverRecord

EC1_REAL_RUN_RECORDS_THRESHOLD = 20

GOLD_RUN_RECORDS_SCHEMA = (
    "record_id VARCHAR, repo VARCHAR, sha VARCHAR, workflow VARCHAR, attempt INTEGER, "
    "agent VARCHAR, provider VARCHAR, model VARCHAR, started_at VARCHAR, finished_at VARCHAR, "
    "tokens_in BIGINT, tokens_out BIGINT, cached_tokens BIGINT, reasoning_tokens BIGINT, "
    "usd DOUBLE, latency_s DOUBLE, acceptance_command VARCHAR, acceptance_exit_code INTEGER, "
    "acceptance_sha256 VARCHAR, verdict VARCHAR, counterfactual VARCHAR, cache_mode VARCHAR, "
    "parent_record_id VARCHAR, owner_interventions BIGINT, quota_units DOUBLE, "
    "quota_kind VARCHAR, source_file VARCHAR"
)


class RunRecordGoldRow(BaseModel):
    model_config = ConfigDict(extra="forbid")
    record_id: str
    repo: str
    sha: str
    workflow: str
    attempt: int = Field(ge=1)
    agent: str
    provider: str
    model: str
    started_at: str
    finished_at: str
    tokens_in: int = Field(ge=0)
    tokens_out: int = Field(ge=0)
    cached_tokens: int = Field(ge=0)
    reasoning_tokens: int = Field(ge=0)
    usd: float | None = Field(default=None, ge=0.0)
    latency_s: float = Field(ge=0.0)
    acceptance_command: str
    acceptance_exit_code: int
    acceptance_sha256: str
    verdict: str
    counterfactual: str | None = None
    cache_mode: str | None = None
    parent_record_id: str | None = None
    owner_interventions: int | None = Field(default=None, ge=0)
    quota_units: float | None = Field(default=None, ge=0.0)
    quota_kind: str | None = None
    source_file: str


def ingest_run_records(
    run_records_dir: Path | None,
    hkit_storage_dir: Path | None,
    silver: list[SilverRecord],
    quarantine: list[QuarantineRecord],
    gold_run_records: list[RunRecordGoldRow],
    schema_path: Path,
) -> int:
    """Ingest ``run_record/1`` JSON receipts strictly READ-ONLY with fail-closed validation."""
    from tempo_data.medallion import (
        EPOCH0,
        _make_quarantine,
        _make_record,
        _normalize_iso_utc,
        redact_text,
    )

    candidate_files: dict[Path, Path] = {}
    search_dirs: list[Path] = []
    if run_records_dir is not None and run_records_dir.is_dir():
        search_dirs.append(run_records_dir)
    if hkit_storage_dir is not None:
        evidence_dir = hkit_storage_dir / "evidence"
        if evidence_dir.is_dir():
            search_dirs.append(evidence_dir)
    for directory in search_dirs:
        for path in sorted(directory.glob("*.json")):
            if path.is_file():
                candidate_files.setdefault(path.resolve(), path)
    if not candidate_files:
        return 0
    validator = jsonschema.Draft202012Validator(json.loads(schema_path.read_text(encoding="utf-8")))
    ingested = 0
    for _resolved, path in sorted(candidate_files.items(), key=lambda kv: str(kv[1])):
        ingested += 1
        raw_text = ""
        try:
            raw_text = path.read_text(encoding="utf-8", errors="replace")
            payload = json.loads(raw_text)
            if not isinstance(payload, dict):
                raise ValueError("run_record JSON must be an object")
            validator.validate(payload)
            cost = payload["cost"]
            acc = payload["acceptance"]
            redacted_cmd, _ = redact_text(str(acc["command"]))
            rec_id = str(payload["record_id"])
            ts = _normalize_iso_utc(payload.get("finished_at") or payload.get("started_at"))
            verdict = str(payload["verdict"])
            gold_run_records.append(
                RunRecordGoldRow(
                    record_id=rec_id,
                    repo=str(payload["repo"]),
                    sha=str(payload["sha"]),
                    workflow=str(payload["workflow"]),
                    attempt=int(payload["attempt"]),
                    agent=str(payload["agent"]),
                    provider=str(payload["provider"]),
                    model=str(payload["model"]),
                    started_at=str(payload.get("started_at") or EPOCH0),
                    finished_at=str(payload.get("finished_at") or EPOCH0),
                    tokens_in=int(cost["tokens_in"]),
                    tokens_out=int(cost["tokens_out"]),
                    cached_tokens=int(cost.get("cached_tokens") or 0),
                    reasoning_tokens=int(cost.get("reasoning_tokens") or 0),
                    usd=None if cost["usd"] is None else float(cost["usd"]),
                    latency_s=float(cost.get("latency_s") or 0.0),
                    acceptance_command=redacted_cmd,
                    acceptance_exit_code=int(acc["exit_code"]),
                    acceptance_sha256=str(acc["sha256"]),
                    verdict=verdict,
                    counterfactual=(
                        str(payload["counterfactual"])
                        if payload.get("counterfactual") is not None
                        else None
                    ),
                    cache_mode=(
                        str(payload["cache_mode"])
                        if payload.get("cache_mode") is not None
                        else None
                    ),
                    parent_record_id=(
                        str(payload["parent_record_id"])
                        if payload.get("parent_record_id") is not None
                        else None
                    ),
                    owner_interventions=payload.get("owner_interventions"),
                    quota_units=cost.get("quota_units"),
                    quota_kind=cost.get("quota_kind"),
                    source_file=path.name,
                )
            )
            silver.append(
                _make_record(
                    f"run_record:{path.stem}:{rec_id}",
                    "run_record",
                    rec_id,
                    ts,
                    str(payload["agent"]),
                    str(payload["model"]),
                    f"{payload['repo']} {rec_id} ({verdict})",
                    (
                        f"repo={payload['repo']} sha={payload['sha']} "
                        f"workflow={payload['workflow']} attempt={payload['attempt']} "
                        f"verdict={verdict} usd={cost['usd']} cmd={redacted_cmd}"
                    ),
                    error_count=0 if verdict == "pass" else 1,
                    rework_count=max(0, int(payload["attempt"]) - 1),
                )
            )
        except Exception as exc:
            quarantine.append(
                _make_quarantine(
                    f"run_record:{path.stem}",
                    "run_record",
                    EPOCH0,
                    f"invalid run_record/1: {exc}",
                    raw_text[:1000],
                )
            )
    return ingested


def ingest_agentsview_telemetry(
    agentsview_dir: Path | None,
    silver: list[SilverRecord],
    quarantine: list[QuarantineRecord],
) -> int:
    """Ingest ``agentsview`` JSONL telemetry strictly READ-ONLY with redaction and quarantine."""
    from tempo_data.medallion import EPOCH0, _make_quarantine, _make_record, _normalize_iso_utc

    if agentsview_dir is None or not agentsview_dir.is_dir():
        return 0
    ingested = 0
    for path in sorted(agentsview_dir.glob("*.jsonl")):
        if not path.is_file():
            continue
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        for line_no, raw_line in enumerate(lines, 1):
            if not raw_line.strip():
                continue
            ingested += 1
            try:
                row = json.loads(raw_line)
                if not isinstance(row, dict):
                    raise ValueError("agentsview row must be a JSON object")
                ev_id = str(row.get("event_id") or row.get("id") or f"{path.stem}:{line_no}")
                session_id = str(row.get("session_id") or path.stem)
                ts = _normalize_iso_utc(str(row.get("timestamp_utc") or row.get("timestamp") or ""))
                agent = str(row.get("agent") or "agentsview")
                model = str(row.get("model") or "unknown")
                title = str(row.get("event_type") or row.get("kind") or "agentsview_event")
                raw_body = json.dumps(row, sort_keys=True)
                status = str(row.get("status") or row.get("verdict") or "").lower()
                errors = 1 if status in ("error", "fail", "failed") else 0
                denies = 1 if status in ("deny", "denied", "blocked") else 0
                silver.append(
                    _make_record(
                        f"agentsview:{path.stem}:{line_no}:{ev_id}",
                        "agentsview",
                        session_id,
                        ts,
                        agent,
                        model,
                        title,
                        raw_body,
                        error_count=errors,
                        deny_count=denies,
                    )
                )
            except Exception as exc:
                quarantine.append(
                    _make_quarantine(
                        f"agentsview:{path.stem}:line:{line_no}",
                        "agentsview",
                        EPOCH0,
                        f"invalid agentsview JSONL: {exc}",
                        raw_line,
                    )
                )
    return ingested


def write_conservation_report(
    dest: Path,
    *,
    timestamp_utc: str,
    ingested: int,
    silver_count: int,
    quarantine_count: int,
    gold_rr_count: int,
    gold_rr_hash: str,
    by_source: dict[str, int],
) -> dict[str, Any]:
    """Write ``gold_conservation_report.json`` asserting exact conservation and EC-1 status."""
    report: dict[str, Any] = {
        "schema_version": "conservation_report/1",
        "timestamp_utc": timestamp_utc,
        "ingested": ingested,
        "silver": silver_count,
        "quarantine": quarantine_count,
        "conservation_ok": ingested == silver_count + quarantine_count,
        "gold_real_run_records": gold_rr_count,
        "gold_run_records_checksum": {"count": gold_rr_count, "sum_hash": gold_rr_hash},
        "ec1_threshold": EC1_REAL_RUN_RECORDS_THRESHOLD,
        "ec1_satisfied": gold_rr_count >= EC1_REAL_RUN_RECORDS_THRESHOLD,
        "by_source": dict(sorted(by_source.items())),
    }
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def ingest_v01_sources(
    cfg: Any,
    silver: list[SilverRecord],
    quarantine: list[QuarantineRecord],
    gold_run_records: list[RunRecordGoldRow],
    by_source: dict[str, int],
) -> int:
    """Ingest run_record/1 and agentsview Bronze inputs and record per-source counts."""
    from tempo_data.verify_common import canonical_schema_path

    schema_path = cfg.schemas_dir / "run_record.schema.json"
    if not schema_path.is_file():
        schema_path = canonical_schema_path("run_record.schema.json")
    rr_count = ingest_run_records(
        cfg.run_records_dir, cfg.hkit_storage_dir, silver, quarantine, gold_run_records, schema_path
    )
    av_count = ingest_agentsview_telemetry(cfg.agentsview_dir, silver, quarantine)
    by_source["run_record"] = by_source.get("run_record", 0) + rr_count
    by_source["agentsview"] = by_source.get("agentsview", 0) + av_count
    return rr_count + av_count
