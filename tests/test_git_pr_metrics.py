"""100% offline tests for Git/PR leading and lagging metrics collector."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb

from tempo_data.git_pr_metrics import (
    CommitSample,
    FixtureGitPrAdapter,
    LocalGitGhAdapter,
    PrSample,
    compute_git_pr_metrics,
    write_git_pr_metrics_parquet,
)


def test_fixture_adapter_revert_rework_and_flaky_ci(tmp_path: Path) -> None:
    now = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    commits = [
        CommitSample("a1", now - timedelta(days=2), "feat: add x", 100, 0, True, False),
        CommitSample("a2", now - timedelta(days=1), "revert: undo x", 0, 20, True, True),
        CommitSample("a3", now - timedelta(days=20), "feat: old", 50, 0, False, False),
    ]
    prs = [
        PrSample(1, commits=2, review_rounds=1, first_pass_ci=True),
        PrSample(2, commits=4, review_rounds=2, first_pass_ci=False),
    ]
    metrics = compute_git_pr_metrics(FixtureGitPrAdapter("demo", commits, prs), now=now)
    assert metrics["survival_rate_14d"] == 0.8
    assert metrics["survival_rate_30d"] == round((150 - 20) / 150, 4)
    assert metrics["spec_rework_rate"] == 0.5
    assert metrics["first_pass_ci_rate"] == 0.5
    assert metrics["ci_test_failure_rate"] == 0.5
    assert metrics["avg_rework_cycles"] == 4.5

    pq = tmp_path / "gold_git_pr_metrics.parquet"
    write_git_pr_metrics_parquet(metrics, pq)
    with duckdb.connect() as conn:
        row = conn.execute(
            "SELECT repo, survival_rate_14d FROM read_parquet(?)", [str(pq)]
        ).fetchone()
    assert row == ("demo", 0.8)


def test_local_git_adapter_on_temp_repo(tmp_path: Path) -> None:
    repo = tmp_path / "temp_repo"
    repo.mkdir()

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.com")
    spec = repo / "docs" / "specs" / "S-001.yaml"
    spec.parent.mkdir(parents=True)
    spec.write_text("id: S-001\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "feat: add spec")
    spec.write_text("id: S-001\nstatus: revised\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "fix: revise spec")

    metrics = compute_git_pr_metrics(LocalGitGhAdapter(repo, use_gh=False))
    assert metrics["commits_sampled"] == 2
    assert metrics["spec_rework_rate"] == 0.5
    assert metrics["survival_rate_14d"] == 1.0
