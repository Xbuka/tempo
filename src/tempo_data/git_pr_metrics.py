"""Zero-cost Git/PR leading & lagging quality metrics behind a Port/Adapter."""

from __future__ import annotations

import argparse
import json
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import duckdb


@dataclass(frozen=True)
class CommitSample:
    sha: str
    committed_at: datetime
    subject: str
    lines_added: int
    lines_reverted: int
    touched_spec: bool
    is_spec_rework: bool


@dataclass(frozen=True)
class PrSample:
    number: int
    commits: int
    review_rounds: int
    first_pass_ci: bool


class GitPrMetricsPort(Protocol):
    repo_name: str

    def load_commits(self, now: datetime) -> list[CommitSample]: ...

    def load_prs(self) -> list[PrSample]: ...


class FixtureGitPrAdapter:
    """100% offline adapter for deterministic tests."""

    def __init__(self, repo_name: str, commits: list[CommitSample], prs: list[PrSample]) -> None:
        self.repo_name = repo_name
        self._commits = commits
        self._prs = prs

    def load_commits(self, now: datetime) -> list[CommitSample]:
        del now
        return list(self._commits)

    def load_prs(self) -> list[PrSample]:
        return list(self._prs)


class LocalGitGhAdapter:
    """Real git CLI + optional gh CLI adapter (falls back cleanly when gh is absent)."""

    def __init__(self, repo_dir: Path, *, use_gh: bool = False, max_commits: int = 200) -> None:
        self.repo_dir = repo_dir.resolve()
        self.repo_name = self.repo_dir.name
        self.use_gh = use_gh
        self.max_commits = max_commits

    def _run(self, args: list[str]) -> str:
        try:
            done = subprocess.run(args, capture_output=True, text=True, check=False, timeout=20)
            return done.stdout if done.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            return ""

    def load_commits(self, now: datetime) -> list[CommitSample]:
        del now
        if not (self.repo_dir / ".git").exists():
            return []
        raw = self._run(
            [
                "git",
                "-C",
                str(self.repo_dir),
                "log",
                f"-n{self.max_commits}",
                "--numstat",
                "--format=__COMMIT__%x1f%H%x1f%aI%x1f%s",
            ]
        )
        samples: list[CommitSample] = []
        seen_specs: set[str] = set()
        current: dict[str, Any] | None = None

        def _flush() -> None:
            if current is None:
                return
            subject = str(current["subject"])
            is_revert = subject.lower().startswith("revert")
            added = int(current["added"])
            reverted = int(current["deleted"]) if is_revert else 0
            spec_files = current["specs"]
            is_rework = any(sf in seen_specs for sf in spec_files)
            seen_specs.update(spec_files)
            samples.append(
                CommitSample(
                    sha=str(current["sha"]),
                    committed_at=current["dt"],
                    subject=subject,
                    lines_added=added,
                    lines_reverted=reverted,
                    touched_spec=bool(spec_files),
                    is_spec_rework=is_rework,
                )
            )

        for line in raw.splitlines():
            if line.startswith("__COMMIT__\x1f"):
                _flush()
                parts = line.split("\x1f", 3)
                try:
                    dt = datetime.fromisoformat(parts[2].replace("Z", "+00:00")).astimezone(UTC)
                except ValueError:
                    dt = datetime.now(UTC)
                current = {
                    "sha": parts[1],
                    "dt": dt,
                    "subject": parts[3] if len(parts) > 3 else "",
                    "added": 0,
                    "deleted": 0,
                    "specs": [],
                }
            elif current is not None and "\t" in line:
                cols = line.split("\t", 2)
                if len(cols) == 3:
                    a_s, d_s, fpath = cols
                    if a_s.isdigit():
                        current["added"] += int(a_s)
                    if d_s.isdigit():
                        current["deleted"] += int(d_s)
                    if fpath.startswith("docs/specs/") and fpath.endswith((".yaml", ".yml")):
                        current["specs"].append(fpath)
        _flush()
        return samples

    def load_prs(self) -> list[PrSample]:
        if not self.use_gh:
            return []
        raw = self._run(
            [
                "gh",
                "pr",
                "list",
                "--state",
                "merged",
                "--limit",
                "50",
                "--json",
                "number,commits,reviews,statusCheckRollup",
            ]
        )
        if not raw.strip():
            return []
        try:
            items = json.loads(raw)
        except ValueError:
            return []
        prs: list[PrSample] = []
        for item in items if isinstance(items, list) else []:
            checks = item.get("statusCheckRollup") or []
            first_pass = (
                all(
                    str(c.get("conclusion") or "").upper() in ("SUCCESS", "SKIPPED") for c in checks
                )
                if checks
                else True
            )
            prs.append(
                PrSample(
                    number=int(item.get("number") or 0),
                    commits=len(item.get("commits") or []),
                    review_rounds=len(item.get("reviews") or []),
                    first_pass_ci=first_pass,
                )
            )
        return prs


def _survival_rate(commits: list[CommitSample], cutoff: datetime) -> float | None:
    window = [c for c in commits if c.committed_at >= cutoff]
    total_added = sum(c.lines_added for c in window)
    if total_added <= 0:
        return None
    reverted = sum(c.lines_reverted for c in window)
    survived = max(0, total_added - reverted)
    return round(survived / total_added, 4)


def compute_git_pr_metrics(
    adapter: GitPrMetricsPort, *, now: datetime | None = None
) -> dict[str, Any]:
    """Compute leading & lagging Git/PR quality indicators deterministically."""
    ref_now = now or datetime.now(UTC)
    commits = adapter.load_commits(ref_now)
    prs = adapter.load_prs()

    spec_touches = sum(1 for c in commits if c.touched_spec)
    spec_reworks = sum(1 for c in commits if c.is_spec_rework)
    spec_rework_rate = round(spec_reworks / spec_touches, 4) if spec_touches > 0 else 0.0

    if prs:
        first_pass_ci_rate = round(sum(1 for p in prs if p.first_pass_ci) / len(prs), 4)
        ci_test_failure_rate = round(1.0 - first_pass_ci_rate, 4)
        avg_rework_cycles = round(sum(p.commits + p.review_rounds for p in prs) / len(prs), 4)
    else:
        first_pass_ci_rate = None
        ci_test_failure_rate = None
        avg_rework_cycles = None

    return {
        "schema_version": "git_pr_metrics/1",
        "repo": adapter.repo_name,
        "computed_at": ref_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "commits_sampled": len(commits),
        "prs_sampled": len(prs),
        "survival_rate_14d": _survival_rate(commits, ref_now - timedelta(days=14)),
        "survival_rate_30d": _survival_rate(commits, ref_now - timedelta(days=30)),
        "spec_rework_rate": spec_rework_rate,
        "first_pass_ci_rate": first_pass_ci_rate,
        "ci_test_failure_rate": ci_test_failure_rate,
        "avg_rework_cycles": avg_rework_cycles,
    }


def write_git_pr_metrics_parquet(metrics: dict[str, Any], dest: Path) -> None:
    """Persist ``gold_git_pr_metrics.parquet`` deterministically via DuckDB."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect() as conn:
        conn.execute(
            "CREATE TABLE t ("
            "schema_version VARCHAR, repo VARCHAR, computed_at VARCHAR, "
            "commits_sampled INTEGER, prs_sampled INTEGER, "
            "survival_rate_14d DOUBLE, survival_rate_30d DOUBLE, "
            "spec_rework_rate DOUBLE, first_pass_ci_rate DOUBLE, "
            "ci_test_failure_rate DOUBLE, avg_rework_cycles DOUBLE)"
        )
        conn.execute(
            "INSERT INTO t VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                metrics["schema_version"],
                metrics["repo"],
                metrics["computed_at"],
                metrics["commits_sampled"],
                metrics["prs_sampled"],
                metrics["survival_rate_14d"],
                metrics["survival_rate_30d"],
                metrics["spec_rework_rate"],
                metrics["first_pass_ci_rate"],
                metrics["ci_test_failure_rate"],
                metrics["avg_rework_cycles"],
            ],
        )
        conn.execute(f"COPY t TO '{dest.as_posix()}' (FORMAT PARQUET)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tempo-git-pr-metrics")
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument(
        "--out", type=Path, default=Path(".storage/medallion/gold/gold_git_pr_metrics.parquet")
    )
    parser.add_argument("--use-gh", action="store_true")
    args = parser.parse_args(argv)
    adapter = LocalGitGhAdapter(args.repo, use_gh=args.use_gh)
    metrics = compute_git_pr_metrics(adapter)
    write_git_pr_metrics_parquet(metrics, args.out)
    print(json.dumps(metrics, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
