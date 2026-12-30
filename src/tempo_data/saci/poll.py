"""Judge the open proposal pull requests from the owner's machine, with no CI runner.

Each run lists open pull requests with ``gh``, reads proposal files as text through
the API (nothing is checked out or executed), judges them with ``agy`` and publishes
the ``proposal-judge`` status and one comment. Fork pull requests are ignored.
``--install`` schedules the run with launchd.
"""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from tempo_data.judge_eval import load_rubric
from tempo_data.saci import proposal
from tempo_data.saci.adapters.agy_review import AgyReviewAdapter

CONTEXT = "proposal-judge"
PREFIX = "mac: "
MARKER = "<!-- proposal-judge -->"
RETRY_AFTER = timedelta(hours=1)
LABEL = "io.github.xbuka.proposal-judge"
RUBRIC = Path(__file__).resolve().parents[3] / "evals" / "saci" / "rubric.json"
_PROPOSAL = re.compile(r"^docs/(adr|specs)/")
_SAFE_NAME = re.compile(r"^([A-Za-z0-9_-][A-Za-z0-9._-]*/)*[A-Za-z0-9_-][A-Za-z0-9._-]*$")


class PollError(RuntimeError):
    """A pull request that could not be judged."""


class GitHub:
    """The few ``gh api`` calls the poll needs."""

    def __init__(self, run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run):
        self._run = run

    def call(self, path: str, *args: str, body: dict[str, Any] | None = None) -> str:
        command = ["gh", "api", path, *args]
        if body is not None:
            command += ["--input", "-"]
        done = self._run(
            command,
            input=None if body is None else json.dumps(body),
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        if done.returncode != 0:
            raise PollError(f"gh api failed: {path.split('?')[0]}")
        return done.stdout

    def get(self, path: str) -> Any:
        return json.loads(self.call(path))

    def pages(self, path: str) -> list[Any]:
        items: list[Any] = []
        sep = "&" if "?" in path else "?"
        for page in range(1, 31):
            batch = self.get(f"{path}{sep}per_page=100&page={page}")
            items += batch
            if len(batch) < 100:
                return items
        raise PollError("too many pages")


def already_judged(statuses: list[dict[str, Any]], now: datetime) -> bool:
    """Only this poll's own statuses count; an ``error`` is retried after a while."""
    for status in statuses:  # newest first
        if status.get("context") != CONTEXT:
            continue
        if not str(status.get("description") or "").startswith(PREFIX):
            continue
        # A run that died leaves "pending" behind, so both are retried later.
        if status.get("state") not in ("error", "pending"):
            return True
        created = datetime.fromisoformat(str(status["created_at"]).replace("Z", "+00:00"))
        return now - created < RETRY_AFTER
    return False


def set_status(gh: GitHub, repo: str, sha: str, state: str, text: str) -> None:
    body = {"state": state, "context": CONTEXT, "description": PREFIX + text}
    gh.call(f"repos/{repo}/statuses/{sha}", "-X", "POST", body=body)


def publish_comment(gh: GitHub, repo: str, number: int, login: str, text: str) -> None:
    body = {"body": f"{MARKER}\n{text[:60000]}"}
    for comment in gh.pages(f"repos/{repo}/issues/{number}/comments"):
        if comment["user"]["login"] == login and comment["body"].startswith(MARKER):
            gh.call(f"repos/{repo}/issues/comments/{comment['id']}", "-X", "PATCH", body=body)
            return
    gh.call(f"repos/{repo}/issues/{number}/comments", "-X", "POST", body=body)


def fetch_proposals(gh: GitHub, repo: str, pr: dict[str, Any], root: Path) -> int:
    number, sha = pr["number"], pr["head"]["sha"]
    files = gh.pages(f"repos/{repo}/pulls/{number}/files")
    fresh = gh.get(f"repos/{repo}/pulls/{number}")
    if fresh["head"]["sha"] != sha or fresh["changed_files"] != len(files):
        raise PollError("the pull request moved or its file list is incomplete")
    count, seen = 0, set()
    for item in files:
        name = item["filename"]
        if item["status"] == "removed" or not _PROPOSAL.match(name):
            continue
        if not _SAFE_NAME.match(name):
            raise PollError("a proposal has an unsupported file name")
        # The Mac's disk ignores case: two such names would overwrite each other.
        if name.casefold() in seen:
            raise PollError("two proposals differ only in letter case")
        seen.add(name.casefold())
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        text = gh.call(
            f"repos/{repo}/contents/{quote(name)}?ref={sha}",
            "-H",
            "Accept: application/vnd.github.raw+json",
        )
        target.write_text(text, encoding="utf-8")
        count += 1
    return count


def judge_pr(
    gh: GitHub,
    repo: str,
    pr: dict[str, Any],
    rubric: dict[str, Any],
    adapter: AgyReviewAdapter,
    login: str,
) -> str:
    """Judge one pull request and return the published state."""
    sha = pr["head"]["sha"]
    with tempfile.TemporaryDirectory(prefix="saci-pr-") as tmp:
        root = Path(tmp)
        count = fetch_proposals(gh, repo, pr, root)
        if count == 0:
            set_status(gh, repo, sha, "success", "no proposal in this PR")
            return "success"
        set_status(gh, repo, sha, "pending", "judging")
        code, lines = proposal.judge(root, rubric, adapter)
    header = ["## Proposal judge", "", f"Head `{sha}`, judged with `agy` on the owner's Mac.", ""]
    publish_comment(gh, repo, pr["number"], login, "\n".join(header + lines))
    state, text = {
        proposal.EXIT_PASS: ("success", f"{count} proposal(s) passed"),
        proposal.EXIT_FAIL: ("failure", "rejected, see the comment"),
    }.get(code, ("error", "not judged, see the comment"))
    set_status(gh, repo, sha, state, text)
    return state


def poll(gh: GitHub, repos: list[str], adapter: AgyReviewAdapter, now: datetime) -> int:
    rubric = load_rubric(RUBRIC)
    login = gh.get("user")["login"]
    failures = 0
    for repo in repos:
        try:
            default = gh.get(f"repos/{repo}")["default_branch"]
            pulls = gh.pages(f"repos/{repo}/pulls?state=open&base={quote(default)}")
        except PollError as exc:
            print(f"{repo}: {exc}", file=sys.stderr)
            failures += 1
            continue
        for pr in pulls:
            if ((pr["head"].get("repo") or {}).get("full_name")) != repo:
                continue  # forks are never read
            try:
                statuses = gh.pages(f"repos/{repo}/commits/{pr['head']['sha']}/statuses")
                if already_judged(statuses, now):
                    continue
                print(f"{repo}#{pr['number']}: {judge_pr(gh, repo, pr, rubric, adapter, login)}")
            except (PollError, OSError, ValueError, subprocess.SubprocessError) as exc:
                print(f"{repo}#{pr['number']}: {exc}", file=sys.stderr)
                failures += 1
    return 1 if failures else 0


def install(repos: list[str], home: Path, run: Callable[..., Any] = subprocess.run) -> Path:
    """Write and load the launchd agent, using this checkout and this shell's PATH."""
    missing = [tool for tool in ("gh", "agy") if shutil.which(tool) is None]
    if missing:
        raise PollError(f"not on PATH: {', '.join(missing)}")
    log = home / "Library" / "Logs" / "proposal-judge.log"
    args = [sys.executable, "-m", "tempo_data.saci.poll"]
    for repo in repos:
        args += ["--repo", repo]
    plist = home / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    plist.parent.mkdir(parents=True, exist_ok=True)
    log.parent.mkdir(parents=True, exist_ok=True)
    plist.write_bytes(
        plistlib.dumps(
            {
                "Label": LABEL,
                "ProgramArguments": args,
                "EnvironmentVariables": {"PATH": os.environ.get("PATH", "")},
                "StartInterval": 300,
                "RunAtLoad": True,
                "StandardOutPath": str(log),
                "StandardErrorPath": str(log),
            }
        )
    )
    domain = f"gui/{os.getuid()}"
    run(["launchctl", "bootout", f"{domain}/{LABEL}"], capture_output=True, check=False)
    run(["launchctl", "bootstrap", domain, str(plist)], check=True)
    return plist


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Judge open proposal PRs with agy")
    parser.add_argument("--repo", action="append", help="owner/name (default Xbuka/lago)")
    parser.add_argument("--install", action="store_true", help="schedule with launchd")
    args = parser.parse_args(argv)
    repos = args.repo or ["Xbuka/lago"]
    if args.install:
        try:
            print(f"installed: {install(repos, Path.home())}")
        except (PollError, OSError, subprocess.CalledProcessError) as exc:
            print(f"tempo-judge-poll: {exc}", file=sys.stderr)
            return 2
        return 0
    try:
        return poll(GitHub(), repos, AgyReviewAdapter(), datetime.now(UTC))
    except (PollError, OSError, subprocess.SubprocessError) as exc:
        print(f"tempo-judge-poll: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
