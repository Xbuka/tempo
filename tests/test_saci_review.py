"""Contract tests for the pull request reviewer with a fake ``agy`` process."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tempo_data.saci import review
from tempo_data.saci.adapters.agy_review import MAX_INPUT_CHARS
from tempo_data.saci.port import DecisionAdapterError

HEAD = "a" * 40
DIFF = "diff --git a/src/a.py b/src/a.py\n+x = 1\n"
LOCK = "diff --git a/uv.lock b/uv.lock\n+hash\n"


def _answer(verdict: str = "approve", severity: str | None = None) -> dict[str, Any]:
    findings = []
    if severity:
        finding = {"severity": severity, "pass": "bugs", "file": "src/a.py", "text": "@owner <x>"}
        findings.append(finding)
    return {"verdict": verdict, "needs_owner": False, "findings": findings}


def _run(tmp_path: Path, monkeypatch, answer: Any, diff: str = DIFF) -> tuple[int, str, list[str]]:
    prompts: list[str] = []

    def fake(command: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        prompts.append(command[2])
        out = json.dumps({"status": "SUCCESS", "structured_output": answer})
        return subprocess.CompletedProcess(command, 0, out, "")

    original = review.AgyReviewAdapter

    class Faked(original):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(model=kwargs["model"], home=tmp_path, run=fake)

    monkeypatch.setattr(review, "AgyReviewAdapter", Faked)
    (tmp_path / "policy.md").write_text("Report bugs.", encoding="utf-8")
    (tmp_path / "pull.json").write_text(json.dumps({"title": "t", "body": "b"}), encoding="utf-8")
    (tmp_path / "diff").write_text(diff, encoding="utf-8")
    out = tmp_path / "review.md"
    code = review.main(
        [
            "--policy",
            str(tmp_path / "policy.md"),
            "--pull",
            str(tmp_path / "pull.json"),
            "--diff",
            str(tmp_path / "diff"),
            "--head",
            HEAD,
            "--out",
            str(out),
            "--result",
            str(tmp_path / "result.json"),
        ]
    )
    return code, out.read_text(encoding="utf-8") if out.exists() else "", prompts


def test_approval_carries_the_rubric_header(tmp_path, monkeypatch) -> None:
    code, out, _ = _run(tmp_path, monkeypatch, _answer(severity="nit"))
    assert code == review.EXIT_APPROVE
    assert out.startswith(f"### Review: rubric v1\nReviewed SHA `{HEAD}`")
    assert "@owner" not in out and "<x>" not in out


@pytest.mark.parametrize("answer", [_answer("changes_requested"), _answer("approve", "important")])
def test_blocking_review_never_looks_like_a_rubric_review(tmp_path, monkeypatch, answer) -> None:
    code, out, _ = _run(tmp_path, monkeypatch, answer)
    assert code == review.EXIT_CHANGES
    assert "rubric v" not in out and "Reviewed SHA" not in out


@pytest.mark.parametrize("answer", [{}, {"verdict": "ok", "needs_owner": False, "findings": []}])
def test_unexpected_answer_fails_closed(tmp_path, monkeypatch, answer) -> None:
    code, out, _ = _run(tmp_path, monkeypatch, answer)
    assert code == review.EXIT_ERROR
    assert out == ""


def test_lockfiles_are_left_out_and_named(tmp_path, monkeypatch) -> None:
    code, out, prompts = _run(tmp_path, monkeypatch, _answer(), DIFF + LOCK)
    assert code == review.EXIT_APPROVE
    assert "+hash" not in prompts[0] and "`uv.lock`" in out


def test_oversized_or_empty_input_is_not_reviewed(tmp_path, monkeypatch) -> None:
    assert (
        _run(tmp_path, monkeypatch, _answer(), "+x = 1\n" * MAX_INPUT_CHARS)[0] == review.EXIT_ERROR
    )
    with pytest.raises(DecisionAdapterError):
        review.build_prompt("policy", "t", "b", "")


def test_redacted_text_is_reported_and_goes_to_the_owner(tmp_path, monkeypatch) -> None:
    secret = "sk-" + "review-1234567890abcdef"
    code, out, prompts = _run(tmp_path, monkeypatch, _answer(), DIFF + f"+token = {secret}\n")
    assert code == review.EXIT_APPROVE
    assert secret not in prompts[0]
    assert "Needs the owner" in out and "hidden from the reviewer" in out
