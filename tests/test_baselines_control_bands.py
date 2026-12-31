"""Deterministic unit & boundary tests for Western Electric control bands and baselines."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tempo_data.baselines import build_baselines_report, render_baselines_markdown
from tempo_data.control_bands import evaluate_all_bands, evaluate_series, load_bands
from tempo_data.medallion import BronzeConfig, run_medallion


def test_western_electric_tiers_and_boundaries() -> None:
    policy = load_bands()
    assert policy["schema_version"] == "bands/1"
    hist = [0.10, 0.12, 0.08, 0.10, 0.11, 0.09]  # mean ~ 0.10, std ~ 0.01414
    assert evaluate_series("ci_test_failure_rate", hist, 0.10, policy)["tier"] == "within_band"
    t1 = evaluate_series("ci_test_failure_rate", hist, 0.12, policy)
    assert t1["tier"] == "1sigma" and t1["action"] == "log"
    assert t1["incident_to_eval_required"] is False
    t2 = evaluate_series("ci_test_failure_rate", hist, 0.135, policy)
    assert t2["tier"] == "2sigma" and t2["action"] == "diagnose_readonly"
    t3 = evaluate_series("ci_test_failure_rate", hist, 0.20, policy)
    assert t3["tier"] == "3sigma" and t3["action"] == "propose"
    assert t3["incident_to_eval_required"] is True

    # Empty / single-sample / zero-variance windows never crash.
    assert evaluate_series("ci_test_failure_rate", [], 0.2, policy)["tier"] == "insufficient_data"
    assert (
        evaluate_series("ci_test_failure_rate", [0.1], 0.2, policy)["tier"] == "insufficient_data"
    )
    flat_ok = evaluate_series("defect_recurrence_rate", [0.0, 0.0, 0.0], 0.0, policy)
    assert flat_ok["tier"] == "within_band" and flat_ok["z_score"] == 0.0
    flat_spike = evaluate_series("defect_recurrence_rate", [0.0, 0.0, 0.0], 0.1, policy)
    assert flat_spike["tier"] == "3sigma" and flat_spike["incident_to_eval_required"] is True


def test_baselines_report_empty_and_populated(tmp_path: Path) -> None:
    empty_report = build_baselines_report(tmp_path / "missing")
    assert empty_report["north_star"]["verified_changes_per_usd"] is None
    assert empty_report["north_star"]["defect_recurrence_rate"] is None

    rr_dir = tmp_path / "evidence"
    rr_dir.mkdir()
    for i, (verdict, usd, cmd) in enumerate(
        [("pass", 0.5, "pytest"), ("fail", 0.2, "cargo test"), ("fail", 0.3, "cargo test")]
    ):
        (rr_dir / f"r{i}.json").write_text(
            json.dumps(
                {
                    "schema_version": "run_record/1",
                    "record_id": f"run-abcdef0-{i + 1}",
                    "repo": "tempo",
                    "sha": "abcdef012345",
                    "workflow": "local",
                    "attempt": 1,
                    "agent": "hkit",
                    "provider": "none",
                    "model": "none",
                    "started_at": "2026-12-28T12:00:00Z",
                    "finished_at": "2026-12-28T12:00:01Z",
                    "cost": {"tokens_in": 10, "tokens_out": 5, "usd": usd},
                    "acceptance": {
                        "command": cmd,
                        "exit_code": 0 if verdict == "pass" else 1,
                        "sha256": "a" * 64,
                    },
                    "verdict": verdict,
                    "artifacts": [],
                }
            ),
            encoding="utf-8",
        )
    out = tmp_path / "medallion"
    run_medallion(
        BronzeConfig(
            feedback_ledger_path=tmp_path / "none.jsonl",
            governance_dir=tmp_path / "none-gov",
            alti_repo_dir=tmp_path / "no-git",
            opencode_db_path=tmp_path / "none.db",
            claude_projects_dir=tmp_path / "none-claude",
            agy_brain_dir=tmp_path / "none-agy",
            pi_sessions_dir=tmp_path / "none-pi",
            run_records_dir=rr_dir,
            output_dir=out,
            project_filter=None,
        )
    )
    report = build_baselines_report(out)
    assert report["north_star"]["verified_changes"] == 1
    assert report["north_star"]["verified_changes_per_usd"] == 1.0
    assert report["north_star"]["defect_recurrence_rate"] == 0.5
    md = render_baselines_markdown(report)
    assert "/Users/" not in md
    assert "/home/" not in md
    bands = evaluate_all_bands({"ci_test_failure_rate": ([0.1, 0.1, 0.12, 0.08], 0.4)})
    assert bands["incident_to_eval_required"] is True


@pytest.mark.parametrize(
    ("costs", "total_usd", "measured", "per_usd"),
    [([None, None], None, 0, None), ([0.5, None], 0.5, 1, 2.0), ([0.0], 0.0, 1, None)],
)
def test_unmeasured_usd_is_never_read_as_zero(
    tmp_path: Path, costs: list[float | None], total_usd: float | None, measured: int, per_usd
) -> None:
    rr_dir = tmp_path / "evidence"
    rr_dir.mkdir()
    for i, usd in enumerate(costs):
        record = {
            "schema_version": "run_record/1",
            "record_id": f"run-abcdef0-{i + 1}",
            "repo": "tempo",
            "sha": "abcdef012345",
            "workflow": "local",
            "attempt": 1,
            "agent": "hkit",
            "provider": "openrouter",
            "model": "some-model",
            "started_at": "2026-12-28T12:00:00Z",
            "finished_at": "2026-12-28T12:00:01Z",
            "cost": {"tokens_in": 10, "tokens_out": 5, "usd": usd},
            "acceptance": {"command": "pytest", "exit_code": 0, "sha256": "a" * 64},
            "verdict": "pass",
            "artifacts": [],
        }
        (rr_dir / f"r{i}.json").write_text(json.dumps(record), encoding="utf-8")
    out = tmp_path / "medallion"
    result = run_medallion(
        BronzeConfig(
            feedback_ledger_path=tmp_path / "none.jsonl",
            governance_dir=tmp_path / "none-gov",
            alti_repo_dir=tmp_path / "no-git",
            opencode_db_path=tmp_path / "none.db",
            claude_projects_dir=tmp_path / "none-claude",
            agy_brain_dir=tmp_path / "none-agy",
            pi_sessions_dir=tmp_path / "none-pi",
            run_records_dir=rr_dir,
            output_dir=out,
            project_filter=None,
        )
    )
    assert result["quarantine_rows"] == 0
    report = build_baselines_report(out)
    shown = "missing" if total_usd is None else total_usd
    coverage = f"({measured}/{len(costs)} records)"
    assert f"**Total USD:** `{shown}` {coverage}" in render_baselines_markdown(report)
    north_star = report["north_star"]
    assert north_star["total_usd"] == total_usd
    assert north_star["usd_measured_records"] == measured
    assert north_star["verified_changes_per_usd"] == per_usd
