"""Contract and conservation tests for run_record/1 and agentsview Medallion ingestion."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import duckdb

from tempo_data.medallion import BronzeConfig, run_medallion


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _valid_run_record(record_id: str, *, cmd: str = "pytest -q", verdict: str = "pass") -> dict:
    return {
        "schema_version": "run_record/1",
        "record_id": record_id,
        "repo": "tempo",
        "sha": "abc1234def5678",
        "workflow": "local",
        "attempt": 1,
        "agent": "hkit",
        "provider": "none",
        "model": "none",
        "started_at": "2026-12-28T12:00:00Z",
        "finished_at": "2026-12-28T12:00:02Z",
        "cost": {
            "tokens_in": 10,
            "tokens_out": 5,
            "cached_tokens": 0,
            "reasoning_tokens": 0,
            "usd": 0.0,
            "latency_s": 2.0,
        },
        "acceptance": {
            "command": cmd,
            "exit_code": 0 if verdict == "pass" else 1,
            "sha256": "a" * 64,
        },
        "verdict": verdict,
        "cache_mode": "on",
        "artifacts": [],
        "parent_record_id": None,
    }


def _empty_cfg(tmp_path: Path, **overrides) -> BronzeConfig:
    return BronzeConfig(
        feedback_ledger_path=tmp_path / "missing-ledger.jsonl",
        governance_dir=tmp_path / "missing-gov",
        alti_repo_dir=tmp_path / "no-git",
        opencode_db_path=tmp_path / "missing.db",
        claude_projects_dir=tmp_path / "missing-claude",
        agy_brain_dir=tmp_path / "missing-agy",
        pi_sessions_dir=tmp_path / "missing-pi",
        output_dir=tmp_path / "out",
        project_filter=None,
        **overrides,
    )


def test_run_records_and_agentsview_exact_conservation_and_redaction(tmp_path: Path) -> None:
    rr_dir = tmp_path / "run_records"
    rr_dir.mkdir()
    av_dir = tmp_path / "agentsview"
    av_dir.mkdir()

    secret_key = "sk-" + "test-" + "1234567890abcdef"
    email = "dev@example.com"
    f_valid = rr_dir / "valid_1.json"
    f_valid.write_text(
        json.dumps(_valid_run_record("run-abc1234-1", cmd=f"verify TOKEN={secret_key} {email}")),
        encoding="utf-8",
    )
    f_fail = rr_dir / "valid_2.json"
    f_fail.write_text(
        json.dumps(_valid_run_record("run-abc1234-2", cmd="cargo test", verdict="fail")),
        encoding="utf-8",
    )
    f_bad_json = rr_dir / "corrupt.json"
    f_bad_json.write_text("{not valid json", encoding="utf-8")
    f_bad_schema = rr_dir / "bad_schema.json"
    bad_obj = _valid_run_record("run-abc1234-3")
    bad_obj["unexpected_key"] = True
    f_bad_schema.write_text(json.dumps(bad_obj), encoding="utf-8")

    av_file = av_dir / "events.jsonl"
    av_file.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "event_id": "e1",
                        "session_id": "s1",
                        "timestamp_utc": "2026-12-28T12:01:00Z",
                        "agent": "pi",
                        "model": "qwen4",
                        "status": "ok",
                        "note": f"contact {email} key={secret_key}",
                    }
                ),
                "{bad agentsview line",
                json.dumps(["not", "an", "object"]),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    before_hashes = {
        p: _sha256_file(p) for p in [f_valid, f_fail, f_bad_json, f_bad_schema, av_file]
    }
    res = run_medallion(_empty_cfg(tmp_path, run_records_dir=rr_dir, agentsview_dir=av_dir))

    # Bronze RO invariant: no input file was modified.
    for path, before in before_hashes.items():
        assert _sha256_file(path) == before

    # Exact conservation: 4 run_record files + 3 agentsview lines = 7 ingested.
    # Valid: 2 run_records + 1 agentsview = 3 silver.
    # Quarantine: 2 bad run_records + 2 bad agentsview = 4 quarantine.
    assert res["bronze_ingested"] == 7
    assert res["silver_rows"] == 3
    assert res["quarantine_rows"] == 4
    assert res["conservation_ok"] is True
    assert res["gold_real_run_records"] == 2
    assert res["ec1_satisfied"] is False

    report_path = tmp_path / "out/gold/gold_conservation_report.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["schema_version"] == "conservation_report/1"
    assert report["ingested"] == report["silver"] + report["quarantine"] == 7
    assert report["gold_real_run_records"] == 2
    assert report["ec1_threshold"] == 20
    assert report["ec1_satisfied"] is False

    # Redaction check across Silver and Gold tables.
    gold_rr_path = tmp_path / "out/gold/gold_run_records.parquet"
    silver_path = tmp_path / "out/silver/records.parquet"
    with duckdb.connect() as conn:
        gold_cmds = [
            r[0]
            for r in conn.execute(
                "SELECT acceptance_command FROM read_parquet(?)", [str(gold_rr_path)]
            ).fetchall()
        ]
        silver_texts = [
            r[0]
            for r in conn.execute(
                "SELECT content_redacted FROM read_parquet(?)", [str(silver_path)]
            ).fetchall()
        ]
    combined = "\n".join(gold_cmds + silver_texts)
    assert secret_key not in combined
    assert email not in combined
    assert "[REDACTED_" in combined


def test_ec1_satisfied_threshold_with_20_real_records(tmp_path: Path) -> None:
    rr_dir = tmp_path / "evidence"
    rr_dir.mkdir()
    for i in range(20):
        (rr_dir / f"r{i:02d}.json").write_text(
            json.dumps(_valid_run_record(f"run-abcdef0-{i + 1}")),
            encoding="utf-8",
        )
    res = run_medallion(_empty_cfg(tmp_path, run_records_dir=rr_dir))
    assert res["conservation_ok"] is True
    assert res["gold_real_run_records"] == 20
    assert res["ec1_satisfied"] is True
