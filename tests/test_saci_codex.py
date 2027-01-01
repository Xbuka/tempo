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
from tempo_data.saci.adapters.codex_review import (
    _EXPECTED_WARNING,
    FEATURES_OFF,
    CodexReviewAdapter,
    _refuse_tool_use,
)
from tempo_data.saci.port import (
    DecisionAdapterError,
    adapter_to_predictor,
    build_decision_adapter,
)

RUBRIC = Path(__file__).resolve().parents[1] / "evals" / "saci" / "rubric.json"
DIMS = tuple(dim["id"] for dim in load_rubric(RUBRIC)["dimensions"])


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
            if command[-2] == "-c":
                return _done(command, 0, "ok")
            if command[-3] == "-c":
                return _done(command, 1)
            if command[-1] == "/bin/cat":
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


def test_quota_words_never_lift_a_denied_tool(tmp_path) -> None:
    codex = FakeCodex()
    agy = AgyReviewAdapter(
        home=tmp_path,
        run=lambda command, **_: subprocess.CompletedProcess(
            command, 3, "", "permission denied: cat quota-429"
        ),
    )
    code, _ = _judge(tmp_path, agy, codex)
    assert code == proposal.EXIT_ERROR and codex.calls == []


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


def test_nothing_is_sent_when_the_codex_folder_can_be_read(tmp_path) -> None:
    (tmp_path / ".codex").mkdir()
    codex = FakeCodex()

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if command[1] == "sandbox" and Path(command[-1]).parent.name == ".codex":
            return _done(command, 0, "read")
        return codex(command, **kwargs)

    with pytest.raises(DecisionAdapterError, match="can read outside"):
        CodexReviewAdapter(home=tmp_path, run=run).ask("prompt", review._SCHEMA)
    assert codex.runs == []


def test_a_work_file_error_never_publishes_a_path(tmp_path) -> None:
    codex = FakeCodex()
    with pytest.raises(DecisionAdapterError, match="work files") as caught:
        CodexReviewAdapter(home=tmp_path / "gone", run=codex).ask("prompt", review._SCHEMA)
    assert str(tmp_path) not in str(caught.value) and codex.runs == []


_STUB = """#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
if args[0] == "sandbox":
    if args[-2] == "-c":
        print("ok")
        sys.exit(0)
    if args[-1] == "/bin/cat":
        print(sys.stdin.read())
        sys.exit(0)
    sys.exit(1)
schema = json.load(open(args[args.index("--output-schema") + 1]))
if "verdict" in schema["properties"]:
    answer = {"verdict": "approve", "needs_owner": False, "findings": []}
else:
    dims = schema["properties"]["dimensions"]["properties"]
    answer = {"dimensions": {d: {"label": "pass", "reason": "fine"} for d in dims},
              "critical_points": []}
open(args[args.index("--output-last-message") + 1], "w").write(json.dumps(answer))
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message"}}))
"""


def _bins(tmp_path: Path, monkeypatch) -> list[str]:
    """A spent ``agy`` and a working ``codex`` on disk, for the two command lines."""
    monkeypatch.setenv("HOME", str(tmp_path))
    agy, codex = tmp_path / "agy", tmp_path / "codex"
    agy.write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
    codex.write_text(_STUB, encoding="utf-8")
    agy.chmod(0o755)
    codex.chmod(0o755)
    return ["--agy-bin", str(agy), "--codex-bin", str(codex)]


def test_the_judge_command_names_the_reserve(tmp_path, monkeypatch) -> None:
    bins = _bins(tmp_path, monkeypatch)
    root, out = tmp_path / "proposals", tmp_path / "out.md"
    root.mkdir()
    (root / "ADR-1.md").write_text("# ADR\nUse a port.", encoding="utf-8")
    args = ["--rubric", str(RUBRIC), "--proposals", str(root), "--out", str(out), *bins]
    assert proposal.main(args) == proposal.EXIT_ERROR
    assert proposal.main([*args, "--fallback", "codex"]) == proposal.EXIT_PASS
    assert "so `codex` judged this" in out.read_text(encoding="utf-8")


def test_the_review_command_names_the_reserve(tmp_path, monkeypatch) -> None:
    bins = _bins(tmp_path, monkeypatch)
    paths = {name: tmp_path / name for name in ("policy", "pull", "files", "out", "result")}
    paths["policy"].write_text("Review.", encoding="utf-8")
    paths["pull"].write_text(json.dumps({"title": "t", "body": "b"}), encoding="utf-8")
    patch = {"filename": "a.py", "status": "modified", "patch": "@@ -1 +1 @@\n-a\n+b"}
    patch.update(additions=1, deletions=1, changes=2)
    paths["files"].write_text(json.dumps([patch]), encoding="utf-8")
    args = [part for name, path in paths.items() for part in (f"--{name}", str(path))]
    args += ["--head", "a" * 40, "--fallback", "codex", *bins]
    assert review.main(args) == review.EXIT_APPROVE
    assert "by `codex` (model `codex-default`)" in paths["out"].read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("events", "message"),
    [
        ("", "no answer"),
        (json.dumps({"type": "turn.completed"}), "no answer"),
        (json.dumps({"type": "item.completed", "item": {"type": "error"}}), "tool"),
        (json.dumps({"type": "item.completed", "item": {"type": None}}), "tool"),
        ("not an event", "unexpected event"),
    ],
)
def test_a_finished_run_without_a_clean_answer_is_refused(tmp_path, events, message) -> None:
    codex = FakeCodex()

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        done = codex(command, **kwargs)
        return _done(command, 0, events) if command[1] == "exec" else done

    with pytest.raises(DecisionAdapterError, match=message):
        CodexReviewAdapter(home=tmp_path, run=run).ask("prompt", review._SCHEMA)


def test_a_crash_with_plain_text_is_reported_as_a_crash(tmp_path) -> None:
    codex = FakeCodex()

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        done = codex(command, **kwargs)
        return _done(command, 7, "panic: boom") if command[1] == "exec" else done

    with pytest.raises(DecisionAdapterError, match="codex exited 7"):
        CodexReviewAdapter(home=tmp_path, run=run).ask("prompt", review._SCHEMA)


def test_probe_and_run_use_the_home_that_was_probed(tmp_path) -> None:
    codex = FakeCodex()
    CodexReviewAdapter(home=tmp_path, run=codex).ask("prompt", review._SCHEMA)
    for command, kwargs in codex.calls:
        assert kwargs["env"]["HOME"] == str(tmp_path)
        assert command[1] == "sandbox" or "CODEX_HOME" not in kwargs["env"]
    probed = [k["env"] for c, k in codex.calls if c[1] == "sandbox" and c[-2] == "/bin/cat"]
    assert {"CODEX_HOME" in env for env in probed} == {True, False}


def test_the_probe_resolves_the_profile_the_way_the_run_does(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "value")
    codex = FakeCodex()
    CodexReviewAdapter(home=tmp_path, run=codex).ask("prompt", review._SCHEMA)
    run = codex.runs[0]
    work = run[run.index("--cd") + 1]
    for command, kwargs in codex.calls:
        assert "-P" not in command and 'default_permissions="saci_locked"' in command
        assert "OPENAI_API_KEY" not in kwargs["env"]
        clean = kwargs["env"].get("CODEX_HOME")
        assert clean is None or not clean.startswith(work + "/")


def test_nothing_is_sent_when_the_home_directory_can_be_written(tmp_path) -> None:
    codex = FakeCodex()

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if command[1] == "sandbox" and command[-3] == "-c":
            return _done(command, 0)
        return codex(command, **kwargs)

    with pytest.raises(DecisionAdapterError, match="can write"):
        CodexReviewAdapter(home=tmp_path, run=run).ask("prompt", review._SCHEMA)
    assert codex.runs == []


def test_a_denied_tool_followed_by_a_hang_is_not_taken_to_the_reserve(tmp_path) -> None:
    codex = FakeCodex()

    def hang(command: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(command, 1, stderr=b"permission denied: read_file")

    code, out = _judge(tmp_path, AgyReviewAdapter(home=tmp_path, run=hang), codex)
    assert code == proposal.EXIT_ERROR and "not allowed" in out and codex.calls == []


@pytest.mark.parametrize("name", ["home", "codex"])
def test_nothing_is_sent_when_one_probed_folder_can_be_written(tmp_path, name) -> None:
    (tmp_path / ".codex").mkdir()
    open_folder = tmp_path if name == "home" else tmp_path / ".codex"
    codex = FakeCodex()

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if command[1] == "sandbox" and command[-3] == "-c":
            target = Path(command[-1])
            if target.parent == open_folder:
                target.write_text("x")
                return _done(command, 0)
        return codex(command, **kwargs)

    with pytest.raises(DecisionAdapterError, match="can write"):
        CodexReviewAdapter(home=tmp_path, run=run).ask("prompt", review._SCHEMA)
    assert codex.runs == []
    assert not list(tmp_path.rglob(".saci-write-*"))


def test_a_tool_item_followed_by_a_hang_is_a_refusal(tmp_path) -> None:
    codex = FakeCodex()
    item = b'{"type": "item.completed", "item": {"type": "command_execution"}}\n{"ty'

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if command[1] == "exec":
            raise subprocess.TimeoutExpired(command, 1, output=item)
        return codex(command, **kwargs)

    with pytest.raises(DecisionAdapterError, match="tried to use a tool"):
        CodexReviewAdapter(home=tmp_path, run=run).ask("prompt", review._SCHEMA)


def test_both_engines_failing_says_why_each_did(tmp_path) -> None:
    code, out = _judge(tmp_path, _agy(tmp_path, 3), FakeCodex(sandbox=False))
    assert code == proposal.EXIT_ERROR
    assert "codex sandbox does not run" in out and "agy exited 3" in out


def test_an_answer_that_only_started_is_no_answer(tmp_path) -> None:
    codex = FakeCodex()

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        done = codex(command, **kwargs)
        if command[1] == "exec":
            done.stdout = done.stdout.replace("item.completed", "item.started")
        return done

    with pytest.raises(DecisionAdapterError, match="no answer"):
        CodexReviewAdapter(home=tmp_path, run=run).ask("prompt", review._SCHEMA)


@pytest.mark.parametrize(
    ("item", "shown"),
    [("command_execution", "command_execution"), ("/Users/x secret", "unnamed"), (7, "unnamed")],
)
def test_the_refusal_names_only_a_plain_item_type(item: object, shown: str) -> None:
    event = json.dumps({"type": "item.completed", "item": {"type": item, "text": "private"}})
    with pytest.raises(DecisionAdapterError) as refused:
        _refuse_tool_use(event, finished=True)
    assert str(refused.value) == f"codex tried to use a tool (item type: {shown})"


def test_only_the_expected_warning_is_let_through() -> None:
    def item(kind: str, **fields: str) -> str:
        return json.dumps({"type": "item.completed", "item": {"type": kind, **fields}})

    warning = item("error", message=_EXPECTED_WARNING)
    answer = item("agent_message", text="ok")
    _refuse_tool_use(f"{warning}\n{answer}", finished=True)
    with pytest.raises(DecisionAdapterError, match="no answer"):
        _refuse_tool_use(warning, finished=True)
    for other in (
        item("error", message="Ignored unknown config key default_permissions"),
        item("error", message=_EXPECTED_WARNING + " more"),
        item("error"),
        item("command_execution", message=_EXPECTED_WARNING),
    ):
        with pytest.raises(DecisionAdapterError, match="tried to use a tool"):
            _refuse_tool_use(f"{other}\n{answer}", finished=True)


def test_codex_is_a_provider_and_keeps_the_lock_for_calibration(tmp_path) -> None:
    codex = FakeCodex()
    adapter = build_decision_adapter("codex")
    assert isinstance(adapter, CodexReviewAdapter)
    adapter.home, adapter._run = tmp_path, codex
    (tmp_path / "artifact.md").write_text("Use a port.", encoding="utf-8")
    predict = adapter_to_predictor(adapter, load_rubric(RUBRIC))
    assert predict({"root": str(tmp_path)}) == dict.fromkeys(DIMS, "pass")
    assert predict.cmd == "codex:codex-default"
    assert "--model" not in codex.runs[-1] and "shell_tool" in codex.runs[-1]
    assert build_decision_adapter("codex", model="m-1").model == "m-1"


def test_calibration_sends_nothing_when_the_sandbox_leaks(tmp_path) -> None:
    codex = FakeCodex(leak=True)
    adapter = build_decision_adapter("codex")
    adapter.home, adapter._run = tmp_path, codex
    (tmp_path / "artifact.md").write_text("Use a port.", encoding="utf-8")
    with pytest.raises(DecisionAdapterError, match="outside its sandbox"):
        adapter_to_predictor(adapter, load_rubric(RUBRIC))({"root": str(tmp_path)})
    assert codex.calls and codex.runs == []
