"""Contract tests for the proposal judge with a fake ``agy`` process."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tempo_data.judge_eval import load_rubric
from tempo_data.saci import proposal
from tempo_data.saci.adapters.agy_review import MAX_INPUT_CHARS, AgyReviewAdapter

RUBRIC = Path(__file__).resolve().parents[1] / "evals" / "saci" / "rubric.json"
DIMS = ("architecture", "clarity", "cohesion", "tradeoffs", "fail_closed")
HOME_PATH = "/Us" + "ers/someone/.ssh/id"


def _answer(label: str = "pass", critical: list[str] | None = None) -> dict[str, Any]:
    return {
        "dimensions": {d: {"label": label, "reason": "because @owner | <x>"} for d in DIMS},
        "critical_points": critical or [],
    }


class FakeAgy:
    def __init__(self, answer: Any = None, *, code: int = 0, err: str = "", out: str | None = None):
        self.answer = _answer() if answer is None else answer
        self.code, self.err, self.out = code, err, out
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(self, command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((command, kwargs))
        out = self.out
        if out is None:
            out = json.dumps({"status": "SUCCESS", "structured_output": self.answer})
        return subprocess.CompletedProcess(command, self.code, out, self.err)


def _run(tmp_path: Path, fake: FakeAgy, text: str | None = "# ADR\nUse a port.") -> tuple[int, str]:
    root = tmp_path / "proposals"
    root.mkdir()
    if text is not None:
        (root / "ADR-1.md").write_text(text, encoding="utf-8")
    adapter = AgyReviewAdapter(home=tmp_path, run=fake)
    code, lines = proposal.judge(root, load_rubric(RUBRIC), adapter)
    return code, "\n".join(lines)


def test_pass_runs_agy_locked_down(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "value")
    secret = "sk-" + "proposal-1234567890abcdef"
    fake = FakeAgy()
    code, out = _run(tmp_path, fake, f"# ADR\ntoken {secret}")
    assert code == proposal.EXIT_PASS
    assert "@owner" not in out and "<x>" not in out
    command, kwargs = fake.calls[0]
    assert command[command.index("--mode") + 1] == "plan"
    assert "--sandbox" in command and "--dangerously-skip-permissions" not in command
    assert "GITHUB_TOKEN" not in kwargs["env"]
    assert "shell" not in kwargs and secret not in command[2]


def test_model_output_is_redacted_before_publishing(tmp_path) -> None:
    code, out = _run(tmp_path, FakeAgy(_answer(critical=[f"see {HOME_PATH}"])))
    assert code == proposal.EXIT_FAIL
    assert HOME_PATH not in out


def test_failed_dimension_rejects(tmp_path) -> None:
    assert _run(tmp_path, FakeAgy(_answer("fail")))[0] == proposal.EXIT_FAIL


@pytest.mark.parametrize(
    "fake",
    [
        FakeAgy(code=1),
        FakeAgy(err="permission denied for read_file"),
        FakeAgy(out="not json"),
        FakeAgy(out=json.dumps({"status": "ERROR"})),
        FakeAgy(out=json.dumps({"status": "SUCCESS", "response": "pass"})),
        FakeAgy({"dimensions": {}, "critical_points": []}),
        FakeAgy({**_answer(), "critical_points": "none"}),
    ],
)
def test_agy_problems_never_approve(tmp_path, fake) -> None:
    assert _run(tmp_path, fake)[0] == proposal.EXIT_ERROR


@pytest.mark.parametrize("text", [None, "", "x " * MAX_INPUT_CHARS])
def test_missing_empty_or_oversized_input_never_approves(tmp_path, text) -> None:
    fake = FakeAgy()
    assert _run(tmp_path, fake, text)[0] == proposal.EXIT_ERROR
    assert fake.calls == []


@pytest.mark.parametrize(
    "value",
    [
        {"permissions": {"allow": ["command(*)"]}},
        {"toolPermission": "always-proceed"},
        {"mcpServers": {"x": {}}},
        {"allowNonWorkspaceAccess": True},
    ],
)
def test_preapproved_tools_never_approve(tmp_path, value) -> None:
    settings = tmp_path / ".gemini" / "antigravity-cli" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps(value), encoding="utf-8")
    fake = FakeAgy()
    assert _run(tmp_path, fake)[0] == proposal.EXIT_ERROR
    assert fake.calls == []


def test_missing_binary_never_approves(tmp_path) -> None:
    root = tmp_path / "p"
    root.mkdir()
    (root / "a.md").write_text("# ADR", encoding="utf-8")
    out = tmp_path / "verdict.md"
    args = ["--rubric", str(RUBRIC), "--proposals", str(root), "--out", str(out)]
    code = proposal.main([*args, "--agy-bin", str(tmp_path / "no-agy")])
    assert code == proposal.EXIT_ERROR


def test_model_links_are_neutralised_and_the_rubric_is_recorded(tmp_path) -> None:
    code, out = _run(tmp_path, FakeAgy(_answer(critical=["![x](https://example.com/p)"])))
    assert code == proposal.EXIT_FAIL
    assert "![x](" not in out
    assert "https://" not in out and proposal._clean("see www.x.io") == "see www\u200b.x.io"
    rubric = "\n".join(proposal.render_rubric(load_rubric(RUBRIC)))
    assert all(f"| {dim} |" in rubric for dim in DIMS)
    assert "<details>" in rubric and "</details>" in rubric


QUESTIONS = """# ADR

## Questions (round 1)

### Q1. Where?
Status: open

- A: here.

Recommendation: **A**.

### Q2. Which?
Status: answered
Answer: yes.

```
### not a heading
Status: open
```
"""
ASK = "## Questions\n### Q1. x\n"


@pytest.mark.parametrize(
    ("text", "count"),
    [
        ("# ADR\nUse a port.", 0),
        (QUESTIONS, 1),
        (QUESTIONS + "\n## Questions (round 2)\n### Q3. x\nStatus: open\nRecommendation: no\n", 2),
        ("## Questions\n1. Where does it run?\n", None),
        (ASK + "Recommendation: yes\n", None),
        (ASK + "Status: open\n", None),
        (ASK + "Status: open\nRecommendation: B\n", None),
        (ASK + "Status: open\nStatus: answered\nRecommendation: yes\n", None),
        (ASK + "```\nStatus: open\n```\nRecommendation: yes\n", None),
        (ASK + "Status: answered\n", None),
        (ASK + "```code``` text\nStatus: open\nRecommendation: yes\n", 1),
        (ASK + "~~~\nStatus: open\n~~~\nRecommendation: yes\n", None),
        (ASK + "````\n```\nStatus: open\n````\nRecommendation: yes\n", None),
        (ASK + "Status: open\nRecommendation: yes \n", 1),
        (ASK + "Status: open\nRecommendation: yes\nRecommendation: no\n", None),
        (ASK + "Status: open\n- A: y\nRecommendation: A hosted runner\n", None),
        (ASK + "Status: open\nRecommendation: yes\n\n# Appendix\n### Notes\n", 1),
        (ASK + "Status: replaced\n### Q1. y\nStatus: replaced\n", None),
        ("## Questions\n" + "".join(f"### Q{n}. x\nStatus: replaced\n" for n in range(6)), None),
    ],
)
def test_open_questions_are_counted_or_reported_unreadable(text, count) -> None:
    assert proposal.open_questions(text) == count


def test_open_questions_are_shown_and_do_not_change_the_verdict(tmp_path) -> None:
    code, out = _run(tmp_path, FakeAgy(), QUESTIONS)
    assert code == proposal.EXIT_PASS
    assert "Open questions: 1." in out
