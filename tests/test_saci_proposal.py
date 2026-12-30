"""Contract tests for the proposal judge against a loopback mock of generateContent."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from tempo_data.judge_eval import load_rubric
from tempo_data.saci import proposal
from tempo_data.saci.adapters.gemini_review import MAX_INPUT_CHARS, GeminiReviewAdapter

RUBRIC = Path(__file__).resolve().parents[1] / "evals" / "saci" / "rubric.json"
DIMS = ("architecture", "clarity", "cohesion", "tradeoffs")


def _answer(label: str = "pass", critical: list[str] | None = None) -> dict[str, Any]:
    return {
        "dimensions": {d: {"label": label, "reason": "because @owner | <x>"} for d in DIMS},
        "critical_points": critical or [],
    }


def _body(answer: Any, finish: str = "STOP") -> dict[str, Any]:
    text = answer if isinstance(answer, str) else json.dumps(answer)
    return {"candidates": [{"finishReason": finish, "content": {"parts": [{"text": text}]}}]}


@pytest.fixture
def mock_api():
    state: dict[str, Any] = {"status": 200, "body": _body(_answer()), "seen": []}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers["Content-Length"])
            state["seen"].append((self.path, json.loads(self.rfile.read(length))))
            self.send_response(state["status"])
            self.end_headers()
            self.wfile.write(json.dumps(state["body"]).encode())

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state["url"] = f"http://127.0.0.1:{server.server_address[1]}/v1beta/models"
    yield state
    server.shutdown()
    server.server_close()


def _run(tmp_path: Path, url: str, text: str | None = "# ADR\nUse a port.") -> tuple[int, str]:
    root = tmp_path / "proposals"
    root.mkdir()
    if text is not None:
        (root / "ADR-1.md").write_text(text, encoding="utf-8")
    adapter = GeminiReviewAdapter(endpoint=url, api_key="mock", attempts=2, backoff_s=0)
    code, lines = proposal.judge(root, load_rubric(RUBRIC), adapter)
    return code, "\n".join(lines)


def test_pass_sends_redacted_text_and_cleans_output(tmp_path, mock_api) -> None:
    secret = "sk-" + "proposal-1234567890abcdef"
    code, out = _run(tmp_path, mock_api["url"], f"# ADR\ntoken {secret}")
    assert code == proposal.EXIT_PASS
    assert "No critical points." in out
    assert "@owner" not in out and "<x>" not in out
    path, payload = mock_api["seen"][0]
    assert path.endswith("/gemini-3.5-flash:generateContent")
    assert secret not in json.dumps(payload)


@pytest.mark.parametrize("answer", [_answer("fail"), _answer(critical=["no rollback"])])
def test_rejection(tmp_path, mock_api, answer) -> None:
    mock_api["body"] = _body(answer)
    assert _run(tmp_path, mock_api["url"])[0] == proposal.EXIT_FAIL


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (500, {}),
        (403, {}),
        (200, {}),
        (200, _body("not json")),
        (200, _body(_answer(), finish="MAX_TOKENS")),
        (200, _body({"dimensions": {}, "critical_points": []})),
        (200, _body({**_answer(), "critical_points": "none"})),
    ],
)
def test_api_problems_never_approve(tmp_path, mock_api, status, body) -> None:
    mock_api["status"], mock_api["body"] = status, body
    assert _run(tmp_path, mock_api["url"])[0] == proposal.EXIT_ERROR


@pytest.mark.parametrize("text", [None, "", "x " * MAX_INPUT_CHARS])
def test_missing_empty_or_oversized_input_never_approves(tmp_path, mock_api, text) -> None:
    assert _run(tmp_path, mock_api["url"], text)[0] == proposal.EXIT_ERROR
    assert mock_api["seen"] == []


def test_missing_key_never_approves(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    root = tmp_path / "p"
    root.mkdir()
    (root / "a.md").write_text("# ADR", encoding="utf-8")
    out = tmp_path / "verdict.md"
    code = proposal.main(["--rubric", str(RUBRIC), "--proposals", str(root), "--out", str(out)])
    assert code == proposal.EXIT_ERROR
    assert "GEMINI_API_KEY" in out.read_text(encoding="utf-8")
