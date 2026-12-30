"""Contract tests for the reserve engine with fake ``agy`` and ``codex`` processes."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tempo_data.judge_eval import load_rubric
from tempo_data.saci import proposal, review
from tempo_data.saci.adapters.agy_review import AgyReviewAdapter
from tempo_data.saci.adapters.codex_review import FEATURES_OFF, CodexReviewAdapter
from tempo_data.saci.port import DecisionAdapterError

RUBRIC = Path(__file__).resolve().parents[1] / "evals" / "saci" / "rubric.json"
DIMS = ("architecture", "clarity", "cohesion", "tradeoffs")


def _answer() -> dict[str, Any]:
    return {
        "dimensions": {d: {"label": "pass", "reason": "fine"} for d in DIMS},
        "critical_points": [],
    }


def _done(command: list[str], code: int = 0, out: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(command, code, out, "")


class FakeCodex:
    def __init__(self, *, item: str = "agent_message", leak: bool = False, sandbox: bool = True):
        self.item, self.leak, self.sandbox = item, leak, sandbox
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(self, command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((command, kwargs))
        if command[1] == "sandbox":
            if command[-2] == "/bin/echo":
                return _done(command, 0, "ok\n") if self.sandbox else _done(command, 1)
            if self.leak:
                return _done(command, 0, Path(command[-1]).read_text(encoding="utf-8"))
            return _done(command, 1)
        answer = Path(command[command.index("--output-last-message") + 1])
        answer.write_text(json.dumps(_answer()), encoding="utf-8")
        event = {"type": "item.completed", "item": {"type": self.item}}
        return _done(command, 0, json.dumps(event))

    @property
    def runs(self) -> list[list[str]]:
        return [command for command, _ in self.calls if command[1] == "exec"]


def _agy(tmp_path: Path, code: int, out: str = "") -> AgyReviewAdapter:
    return AgyReviewAdapter(home=tmp_path, run=lambda command, **_: _done(command, code, out))


def _judge(tmp_path: Path, agy: AgyReviewAdapter, codex: FakeCodex | None) -> tuple[int, str]:
    root = tmp_path / "proposals"
    root.mkdir()
    (root / "ADR-1.md").write_text("# ADR\nUse a port.", encoding="utf-8")
    reserve = None if codex is None else CodexReviewAdapter(home=tmp_path, run=codex)
    code, lines = proposal.judge(root, load_rubric(RUBRIC), agy, reserve)
    return code, "\n".join(lines)


def test_reserve_judges_locked_down_when_agy_has_no_quota(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "value")
    codex = FakeCodex()
    code, out = _judge(tmp_path, _agy(tmp_path, 3), codex)
    assert code == proposal.EXIT_PASS
    assert "`agy` gave no answer, so `codex` judged this." in out
    command, kwargs = codex.calls[-1]
    assert "Use a port." in kwargs["input"] and "Use a port." not in " ".join(command)
    assert "GITHUB_TOKEN" not in kwargs["env"]
    assert "--ignore-user-config" in command and 'approval_policy="never"' in command
    assert all(command[command.index(name) - 1] == "--disable" for name in FEATURES_OFF)
    schema = codex.calls[-1][0][command.index("--output-schema") + 1]
    assert not Path(schema).exists()


def test_an_exhausted_quota_reaches_the_reserve_whatever_else_agy_prints(tmp_path) -> None:
    agy = AgyReviewAdapter(
        home=tmp_path,
        run=lambda command, **_: subprocess.CompletedProcess(
            command, 3, "", "429 RESOURCE_EXHAUSTED: permission to retry later"
        ),
    )
    code, _ = _judge(tmp_path, agy, FakeCodex())
    assert code == proposal.EXIT_PASS


def test_reserve_is_off_unless_asked_for(tmp_path) -> None:
    code, out = _judge(tmp_path, _agy(tmp_path, 3), None)
    assert code == proposal.EXIT_ERROR and "agy exited 3" in out


def test_a_bad_answer_from_agy_is_not_taken_to_the_reserve(tmp_path) -> None:
    codex = FakeCodex()
    code, _ = _judge(tmp_path, _agy(tmp_path, 0, "not json"), codex)
    assert code == proposal.EXIT_ERROR and codex.calls == []


def test_a_crash_after_a_denied_tool_is_not_taken_to_the_reserve(tmp_path) -> None:
    codex = FakeCodex()
    agy = AgyReviewAdapter(
        home=tmp_path,
        run=lambda command, **_: subprocess.CompletedProcess(command, 1, "", "permission denied"),
    )
    code, out = _judge(tmp_path, agy, codex)
    assert code == proposal.EXIT_ERROR and "tool it was not allowed" in out and codex.calls == []


@pytest.mark.parametrize("fake", [FakeCodex(leak=True), FakeCodex(sandbox=False)])
def test_nothing_is_sent_without_a_proven_lockdown(tmp_path, fake) -> None:
    fake.calls.clear()
    code, _ = _judge(tmp_path, _agy(tmp_path, 3), fake)
    assert code == proposal.EXIT_ERROR and fake.runs == []
    assert list(tmp_path.glob(".saci-canary-*")) == []


@pytest.mark.parametrize("item", ["tool_call", "command_execution", "web_search", "file_change"])
def test_a_run_that_used_a_tool_is_refused(tmp_path, item) -> None:
    code, out = _judge(tmp_path, _agy(tmp_path, 3), FakeCodex(item=item))
    assert code == proposal.EXIT_ERROR and "codex tried to use a tool" in out


def test_review_schema_is_closed_for_the_reserve(tmp_path) -> None:
    seen: dict[str, Any] = {}
    codex = FakeCodex()

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if command[1] == "exec":
            path = Path(command[command.index("--output-schema") + 1])
            seen.update(json.loads(path.read_text(encoding="utf-8")))
        return codex(command, **kwargs)

    CodexReviewAdapter(home=tmp_path, run=run).ask("prompt", review._SCHEMA)
    assert seen["additionalProperties"] is False
    assert seen["properties"]["findings"]["items"]["additionalProperties"] is False


def test_a_failing_reserve_never_approves(tmp_path) -> None:
    def run(command: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError(command[0])

    with pytest.raises(DecisionAdapterError, match="codex did not run"):
        CodexReviewAdapter(home=tmp_path, run=run).ask("prompt", review._SCHEMA)
