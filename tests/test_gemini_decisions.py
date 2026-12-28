"""Offline and local-mock-HTTP tests for Gemini Decisions API adapter & GOLD_REVIEW.md UX."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tempo_data.gemini_decisions import (
    DecisionsError,
    build_decisions_payload,
    call_gemini_decisions,
    parse_decisions_response,
)
from tempo_data.judge_cascade import _headers
from tempo_data.judge_eval import render_gold_review_markdown

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SACI_DIR = _REPO_ROOT / "evals" / "saci"


def test_build_payload_redacts_secrets_and_maps_noul() -> None:
    secret = "sk-" + "dec-" + "1234567890abcdef"
    rubric = {
        "version": 1,
        "id": "demo",
        "dimensions": [
            {
                "id": "architecture",
                "kind": "model",
                "labels": ["pass", "fail"],
                "description": "Respects layers.",
                "threshold": 0.9,
            }
        ],
    }
    payload = build_decisions_payload(f"token={secret} dev@example.com", rubric)
    assert payload["model"] == "gemini-decision-2"
    assert secret not in payload["input"]
    assert "dev@example.com" not in payload["input"]
    assert "[REDACTED_" in payload["input"]
    assert payload["questions"]["architecture"]["type"] == "noul"


def test_parse_decisions_response_dict_list_and_missing_fail_closed() -> None:
    dict_body = {
        "answers": {
            "architecture": {"probability": 0.92},
            "clarity": {"yes_probability": 0.2},
        }
    }
    labels, confs = parse_decisions_response(dict_body, ["architecture", "clarity"])
    assert labels == {"architecture": "pass", "clarity": "fail"}
    assert confs == {"architecture": 0.92, "clarity": 0.2}

    list_body = {
        "decisions": [
            {"id": "architecture", "score": 0.8},
            {"id": "clarity", "confidence": 0.4},
        ]
    }
    labels2, confs2 = parse_decisions_response(list_body, ["architecture", "clarity"])
    assert labels2 == {"architecture": "pass", "clarity": "fail"}
    assert confs2 == {"architecture": 0.8, "clarity": 0.4}

    with pytest.raises(DecisionsError, match="missing dimension 'clarity'"):
        parse_decisions_response({"answers": {"architecture": 0.9}}, ["architecture", "clarity"])


def test_call_gemini_decisions_mock_http_and_missing_key(monkeypatch: pytest.MonkeyPatch) -> None:
    rubric = json.loads((_SACI_DIR / "rubric.json").read_text(encoding="utf-8"))
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(DecisionsError, match="GEMINI_API_KEY"):
        call_gemini_decisions("hello", rubric)

    seen: list[tuple[str, dict[str, str], dict]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            seen.append((self.path, dict(self.headers.items()), json.loads(raw)))
            reply = {
                "answers": {
                    "architecture": {"probability": 0.95},
                    "clarity": {"probability": 0.91},
                    "cohesion": {"probability": 0.88},
                    "tradeoffs": {"probability": 0.12},
                }
            }
            data = json.dumps(reply).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        mock_key = "mock-" + "key-" + "value"
        labels, confs = call_gemini_decisions(
            "Clean Port/Adapter design",
            rubric,
            api_key=mock_key,
            endpoint=f"http://127.0.0.1:{port}/v1beta/decisions",
        )
        assert labels == {
            "architecture": "pass",
            "clarity": "pass",
            "cohesion": "pass",
            "tradeoffs": "fail",
        }
        assert confs["tradeoffs"] == 0.12
        path, headers, body = seen[0]
        assert path == "/v1beta/decisions"
        lower_headers = {k.lower(): v for k, v in headers.items()}
        assert lower_headers.get("x-goog-api-key") == mock_key
        assert body["model"] == "gemini-decision-2"
    finally:
        server.shutdown()
        server.server_close()


def test_judge_cascade_headers_uses_x_goog_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-only-token")
    hdrs = _headers(
        {"api_key_env": "GEMINI_API_KEY"},
        "https://generativelanguage.googleapis.com/v1beta/decisions",
    )
    assert hdrs.get("x-goog-api-key") == "test-only-token"
    assert "Authorization" not in hdrs


def test_gold_review_markdown_matches_committed_sheet() -> None:
    rendered = render_gold_review_markdown(_SACI_DIR / "rubric.json", _SACI_DIR / "gold.jsonl")
    assert "pass_01_port_adapter" in rendered
    assert "fail_12_tradeoffs_no_failure_mode" in rendered
    assert "/Users/" not in rendered
    assert "/home/" not in rendered
    committed = (_SACI_DIR / "GOLD_REVIEW.md").read_text(encoding="utf-8")
    assert rendered == committed
