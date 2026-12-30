"""Tests for the local proposal poll with a fake GitHub and a fake ``agy``."""

from __future__ import annotations

import plistlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tempo_data.saci import poll
from tempo_data.saci.adapters.agy_review import Review
from tempo_data.saci.port import DecisionAdapterError

NOW = datetime(2026, 1, 1, tzinfo=UTC)
REPO = "o/r"


def _pr(number: int = 1, repo: str = REPO) -> dict[str, Any]:
    return {"number": number, "head": {"sha": "abc", "repo": {"full_name": repo}}}


class FakeGitHub(poll.GitHub):
    def __init__(self, names: list[str], statuses: list[dict[str, Any]] | None = None, pr=None):
        self.names, self.statuses, self.pr = names, statuses or [], pr or _pr()
        self.posted: list[tuple[str, dict[str, Any]]] = []

    def call(self, path: str, *args: str, body: dict[str, Any] | None = None) -> str:
        if body is not None:
            self.posted.append((path, body))
            return "{}"
        return "# ADR"

    def get(self, path: str) -> Any:
        if path == "user":
            return {"login": "owner"}
        if path == f"repos/{REPO}":
            return {"default_branch": "main"}
        return {"head": self.pr["head"], "changed_files": len(self.names)}

    def pages(self, path: str) -> list[Any]:
        if "/files" in path:
            return [{"filename": n, "status": "added"} for n in self.names]
        if "/statuses" in path:
            return self.statuses
        if "/comments" in path:
            return []
        return [self.pr]


class FakeAdapter:
    def __init__(self, label: str = "pass", error: bool = False):
        self.label, self.error, self.calls = label, error, 0

    def review(self, text: str, rubric: dict[str, Any]) -> Review:
        self.calls += 1
        if self.error:
            raise DecisionAdapterError("agy exited 1")
        return Review(labels={"clarity": self.label}, reasons={}, critical_points=[])


def _states(gh: FakeGitHub) -> list[str]:
    return [body["state"] for path, body in gh.posted if "/statuses/" in path]


@pytest.mark.parametrize(
    ("adapter", "state"),
    [
        (FakeAdapter(), "success"),
        (FakeAdapter("fail"), "failure"),
        (FakeAdapter(error=True), "error"),
    ],
)
def test_proposal_gets_a_comment_and_a_status(adapter, state) -> None:
    gh = FakeGitHub(["docs/adr/A.md", "src/x.py"])
    assert poll.poll(gh, [REPO], adapter, NOW) == 0
    assert _states(gh) == ["pending", state]
    assert adapter.calls == 1
    assert any(body.get("body", "").startswith(poll.MARKER) for _, body in gh.posted)


def test_names_differing_only_in_case_never_pass() -> None:
    gh, adapter = FakeGitHub(["docs/adr/A.md", "docs/adr/a.md"]), FakeAdapter()
    assert poll.poll(gh, [REPO], adapter, NOW) == 1
    assert "success" not in _states(gh) and adapter.calls == 0


def test_pr_without_proposal_passes_without_agy() -> None:
    gh, adapter = FakeGitHub(["src/x.py"]), FakeAdapter()
    poll.poll(gh, [REPO], adapter, NOW)
    assert _states(gh) == ["success"] and adapter.calls == 0


def test_fork_is_ignored() -> None:
    gh = FakeGitHub(["docs/adr/A.md"], pr=_pr(repo="someone/r"))
    poll.poll(gh, [REPO], FakeAdapter(), NOW)
    assert gh.posted == []


def _status(state: str, description: str, age: timedelta = timedelta()) -> dict[str, Any]:
    created = (NOW - age).isoformat()
    return {
        "context": "proposal-judge",
        "state": state,
        "description": description,
        "created_at": created,
    }


@pytest.mark.parametrize(
    ("status", "judged"),
    [
        (_status("success", "mac: 1 proposal(s) passed"), True),
        (_status("success", "No proposal in this PR"), False),
        (_status("error", "mac: not judged"), True),
        (_status("error", "mac: not judged", timedelta(hours=2)), False),
        (_status("pending", "mac: judging", timedelta(hours=2)), False),
    ],
)
def test_already_judged(status, judged) -> None:
    assert poll.already_judged([status], NOW) is judged


def test_install_writes_a_launchd_agent(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(poll.shutil, "which", lambda tool: f"/bin/{tool}")
    commands: list[list[str]] = []
    plist = poll.install([REPO], tmp_path, run=lambda command, **_: commands.append(command))
    data = plistlib.loads(plist.read_bytes())
    assert data["ProgramArguments"][-2:] == ["--repo", REPO]
    assert [c[1] for c in commands] == ["bootout", "bootstrap"]


def test_install_needs_the_tools(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(poll.shutil, "which", lambda tool: None)
    with pytest.raises(poll.PollError, match="agy"):
        poll.install([REPO], tmp_path)
