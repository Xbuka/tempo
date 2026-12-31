"""North-star cost/defect baselines and deterministic control-band reporter."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb

from tempo_data.control_band_events import (
    build_events,
    load_records,
    observations_from_records,
    rollup_intent_metrics,
    write_events,
)
from tempo_data.control_bands import evaluate_all_bands, load_bands
from tempo_data.medallion import redact_text


def _load_run_records_stats(parquet_path: Path) -> dict[str, Any]:
    if not parquet_path.is_file():
        return {
            "total_records": 0,
            "verified_changes": 0,
            "failed_records": 0,
            "total_usd": 0.0,
            "usd_measured_records": 0,
            "verified_changes_per_usd": None,
            "defect_recurrence_rate": None,
        }
    with duckdb.connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*), "
            "SUM(CASE WHEN verdict = 'pass' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN verdict != 'pass' THEN 1 ELSE 0 END), "
            "SUM(usd), "
            "COUNT(usd), "
            "SUM(CASE WHEN verdict = 'pass' AND usd IS NOT NULL THEN 1 ELSE 0 END) "
            "FROM read_parquet(?)",
            [str(parquet_path)],
        ).fetchone()
        dup_row = conn.execute(
            "SELECT COUNT(*) FROM ("
            "  SELECT repo, acceptance_command, COUNT(*) AS c "
            "  FROM read_parquet(?) WHERE verdict != 'pass' "
            "  GROUP BY repo, acceptance_command HAVING c > 1"
            ")",
            [str(parquet_path)],
        ).fetchone()
    total = int(row[0] or 0)
    passed = int(row[1] or 0)
    failed = int(row[2] or 0)
    measured = int(row[4] or 0)
    # An unmeasured cost is never zero: with no measured record there is no total.
    total_usd = None if total > 0 and measured == 0 else round(float(row[3] or 0.0), 6)
    measured_passed = int(row[5] or 0)
    recurring = int(dup_row[0] or 0)
    vc_per_usd = round(measured_passed / total_usd, 4) if total_usd else None
    recurrence = round(recurring / failed, 4) if failed > 0 else (0.0 if total > 0 else None)
    return {
        "total_records": total,
        "verified_changes": passed,
        "failed_records": failed,
        "total_usd": total_usd,
        "usd_measured_records": measured,
        "verified_changes_per_usd": vc_per_usd,
        "defect_recurrence_rate": recurrence,
    }


def _load_git_pr_metrics(parquet_path: Path) -> dict[str, Any] | None:
    if not parquet_path.is_file():
        return None
    with duckdb.connect() as conn:
        row = conn.execute(
            "SELECT repo, survival_rate_14d, survival_rate_30d, spec_rework_rate, "
            "first_pass_ci_rate, ci_test_failure_rate, avg_rework_cycles "
            "FROM read_parquet(?) LIMIT 1",
            [str(parquet_path)],
        ).fetchone()
    if row is None:
        return None
    return {
        "repo": str(row[0]),
        "survival_rate_14d": float(row[1]) if row[1] is not None else None,
        "survival_rate_30d": float(row[2]) if row[2] is not None else None,
        "spec_rework_rate": float(row[3]) if row[3] is not None else None,
        "first_pass_ci_rate": float(row[4]) if row[4] is not None else None,
        "ci_test_failure_rate": float(row[5]) if row[5] is not None else None,
        "avg_rework_cycles": float(row[6]) if row[6] is not None else None,
    }


def build_baselines_report(
    medallion_dir: Path,
    *,
    bands_path: Path | None = None,
    history: dict[str, list[float]] | None = None,
    post_deploy_5xx_rate: float | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute north-star baselines and Western Electric control-band checks."""
    gold_dir = medallion_dir / "gold"
    rr_stats = _load_run_records_stats(gold_dir / "gold_run_records.parquet")
    git_metrics = _load_git_pr_metrics(gold_dir / "gold_git_pr_metrics.parquet")
    policy = load_bands(bands_path)

    records = load_records(gold_dir / "gold_run_records.parquet")
    now = now or datetime.now(UTC)
    observations = observations_from_records(records, now)
    if git_metrics and git_metrics.get("ci_test_failure_rate") is not None:
        baseline, _ = observations["ci_test_failure_rate"]
        observations["ci_test_failure_rate"] = (baseline, git_metrics["ci_test_failure_rate"])
    observations["post_deploy_5xx_rate"] = ([], post_deploy_5xx_rate)
    for name, series in (history or {}).items():
        observations[name] = (series, observations.get(name, ([], None))[1])
    bands_eval = evaluate_all_bands(observations, policy)
    return {
        "schema_version": "baselines/1",
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "north_star": rr_stats,
        "intent_metrics": rollup_intent_metrics(records),
        "git_pr_metrics": git_metrics,
        "control_bands": bands_eval,
    }


def _intent_lines(metrics: dict[str, Any]) -> list[str]:
    def show(name: str, item: dict[str, Any]) -> str:
        value = "missing" if item["value"] is None else item["value"]
        coverage = f"{item['measured_records']}/{item['total_records']} records"
        return f"- **`{name}`:** `{value}` ({coverage})"

    lines = [
        show(
            "owner_interventions_per_verified_change",
            metrics["owner_interventions_per_verified_change"],
        )
    ]
    quota = metrics["quota_per_verified_change"]
    if not quota:
        lines.append("- **`quota_per_verified_change`:** `missing`")
    lines += [show(f"quota_per_verified_change[{k}]", v) for k, v in sorted(quota.items())]
    return lines


def render_baselines_markdown(report: dict[str, Any]) -> str:
    ns = report["north_star"]
    cb = report["control_bands"]
    lines = [
        "# Boiuna North-Star Baselines & Control Bands",
        "",
        f"- **Generated:** `{report['generated_at']}`",
        f"- **Total `run_record/1`:** `{ns['total_records']}` "
        f"(pass=`{ns['verified_changes']}`, fail=`{ns['failed_records']}`)",
        f"- **Total USD:** `{'missing' if ns['total_usd'] is None else ns['total_usd']}` "
        f"({ns['usd_measured_records']}/{ns['total_records']} records)",
        f"- **`verified_changes / USD`:** `{ns['verified_changes_per_usd']}`",
        f"- **`defect_recurrence_rate`:** `{ns['defect_recurrence_rate']}`",
        f"- **`incident_to_eval_required`:** `{cb['incident_to_eval_required']}`",
        *_intent_lines(report["intent_metrics"]),
        "",
        "## Western Electric Control Bands",
        "",
        "| Metric | Current | Mean | Stddev | Z-Score | Tier | Action |",
        "| --- | ---: | ---: | ---: | ---: | --- | --- |",
    ]
    for m in cb["metrics"]:
        lines.append(
            f"| `{m['metric']}` | `{m['current']}` | `{m['mean']}` | `{m['stddev']}` | "
            f"`{m['z_score']}` | `{m['tier']}` | `{m['action']}` |"
        )
    if report.get("git_pr_metrics"):
        gm = report["git_pr_metrics"]
        lines.extend(
            [
                "",
                f"## Git/PR Metrics (`{gm['repo']}`)",
                "",
                f"- **14d survival:** `{gm['survival_rate_14d']}`",
                f"- **30d survival:** `{gm['survival_rate_30d']}`",
                f"- **Spec rework rate:** `{gm['spec_rework_rate']}`",
                f"- **First-pass CI rate:** `{gm['first_pass_ci_rate']}`",
                f"- **Avg rework cycles:** `{gm['avg_rework_cycles']}`",
            ]
        )
    text, _ = redact_text("\n".join(lines) + "\n")
    return text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tempo-baselines")
    parser.add_argument("--medallion-dir", type=Path, default=Path(".storage/medallion"))
    parser.add_argument("--bands", type=Path, default=None)
    parser.add_argument("--out-dir", type=Path, default=None)
    args = parser.parse_args(argv)
    report = build_baselines_report(args.medallion_dir, bands_path=args.bands)
    out_dir = args.out_dir or (args.medallion_dir / "baselines")
    out_dir.mkdir(parents=True, exist_ok=True)
    raw_json, _ = redact_text(json.dumps(report, indent=2) + "\n")
    (out_dir / "baselines.json").write_text(raw_json, encoding="utf-8")
    (out_dir / "baselines.md").write_text(render_baselines_markdown(report), encoding="utf-8")
    write_events(build_events(report["control_bands"], report["generated_at"]), out_dir)
    print(raw_json.strip())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
