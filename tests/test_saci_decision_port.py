"""Offline and local-mock-HTTP contract tests for ``saci`` DecisionPort & pluggable adapters."""

from __future__ import annotations

import json
import shlex
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from tempo_data.judge_cascade import _headers
from tempo_data.judge_eval import render_gold_review_markdown, run_eval
from tempo_data.saci import (
    PROVIDERS,
    DecisionAdapterError,
    DecisionPort,
    adapter_to_predictor,
    build_decision_adapter,
    parse_calibrated_response,
    rubric_noul_questions,
    sanitize_input,
)
from tempo_data.saci.adapters import (
    CommandPredictorAdapter,
    GeminiDecisionsAdapter,
    JevHttpAdapter,
    LocalEngineAdapter,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SACI_DIR = _REPO_ROOT / "evals" / "saci"


def _mini_rubric() -> dict[str, Any]:
    return {
        "version": 1,
        "id": "mini-saci",
        "dimensions": [
            {
                "id": "architecture",
                "kind": "model",
                "labels": ["pass", "fail"],
                "description": "Respects layer boundaries.",
                "threshold": 0.9,
            },
            {
                "id": "clarity",
                "kind": "model",
                "labels": ["pass", "fail"],
                "description": "Clear naming and flow.",
                "threshold": 0.9,
            },
        ],
    }


def _start_mock_server(
    responder: Any,
) -> tuple[ThreadingHTTPServer, int, list[tuple[str, dict[str, str], dict[str, Any]]]]:
    seen: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            body = json.loads(raw)
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            seen.append((self.path, hdrs, body))
            reply = responder(self.path, hdrs, body)
            data = json.dumps(reply).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port, seen


def test_registry_and_protocol_conformance() -> None:
    assert PROVIDERS == ("gemini-decisions", "jev", "local-engine", "command")
    assert isinstance(build_decision_adapter("gemini-decisions"), GeminiDecisionsAdapter)
    assert isinstance(
        build_decision_adapter("jev", endpoint="http://127.0.0.1:9999/eval"),
        JevHttpAdapter,
    )
    assert isinstance(build_decision_adapter("local-engine"), LocalEngineAdapter)
    assert isinstance(build_decision_adapter("command", command="true"), CommandPredictorAdapter)
    for adapter in (
        GeminiDecisionsAdapter(),
        JevHttpAdapter(endpoint="http://127.0.0.1:9999/eval"),
        LocalEngineAdapter(),
        CommandPredictorAdapter(command="true"),
    ):
        assert isinstance(adapter, DecisionPort)
    with pytest.raises(DecisionAdapterError, match="unknown decision provider"):
        build_decision_adapter("not-a-provider")


def test_central_sanitize_input_and_noul_questions() -> None:
    secret = "sk-" + "port-" + "1234567890abcdef"
    redacted = sanitize_input(f"token={secret} dev@example.com")
    assert secret not in redacted
    assert "dev@example.com" not in redacted
    assert "[REDACTED_" in redacted
    questions = rubric_noul_questions(_mini_rubric())
    assert set(questions) == {"architecture", "clarity"}
    assert questions["architecture"]["type"] == "noul"
    with pytest.raises(DecisionAdapterError, match="zero dimensions"):
        rubric_noul_questions({"dimensions": []})


def test_parse_calibrated_response_variants_and_fail_closed() -> None:
    dict_body = {
        "answers": {
            "architecture": {"probability": 0.92},
            "clarity": {"yes_probability": 0.2},
        }
    }
    labels, confs = parse_calibrated_response(dict_body, ["architecture", "clarity"])
    assert labels == {"architecture": "pass", "clarity": "fail"}
    assert confs == {"architecture": 0.92, "clarity": 0.2}

    list_body = {
        "decisions": [
            {"id": "architecture", "score": 0.8},
            {"id": "clarity", "confidence": 0.4},
        ]
    }
    labels2, confs2 = parse_calibrated_response(list_body, ["architecture", "clarity"])
    assert labels2 == {"architecture": "pass", "clarity": "fail"}
    assert confs2 == {"architecture": 0.8, "clarity": 0.4}

    with pytest.raises(DecisionAdapterError, match="missing dimension 'clarity'"):
        parse_calibrated_response({"answers": {"architecture": 0.9}}, ["architecture", "clarity"])
    with pytest.raises(DecisionAdapterError, match="missing numeric probability"):
        parse_calibrated_response({"answers": {"architecture": "yes"}}, ["architecture"])


def test_gemini_decisions_adapter_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    rubric = _mini_rubric()
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(DecisionAdapterError, match="GEMINI_API_KEY"):
        GeminiDecisionsAdapter().decide("hello", rubric)

    server, port, seen = _start_mock_server(
        lambda _p, _h, _b: {
            "answers": {
                "architecture": {"probability": 0.95},
                "clarity": {"probability": 0.15},
            }
        }
    )
    try:
        mock_key = "mock-" + "key-" + "value"
        secret = "sk-" + "gem-" + "1234567890abcdef"
        adapter = build_decision_adapter(
            "gemini-decisions",
            endpoint=f"http://127.0.0.1:{port}/v1beta/decisions",
            api_key=mock_key,
        )
        result = adapter.decide(f"key={secret}", rubric)
        assert result.provider == "gemini-decisions"
        assert result.model == "gemini-decision-2"
        assert result.labels == {"architecture": "pass", "clarity": "fail"}
        assert result.confidences == {"architecture": 0.95, "clarity": 0.15}
        path, headers, body = seen[0]
        assert path == "/v1beta/decisions"
        assert headers.get("x-goog-api-key") == mock_key
        assert secret not in body["input"]
    finally:
        server.shutdown()
        server.server_close()


def test_jev_http_adapter_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    rubric = _mini_rubric()
    monkeypatch.delenv("JEV_ENDPOINT", raising=False)
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    with pytest.raises(DecisionAdapterError, match="JEV_ENDPOINT"):
        JevHttpAdapter().decide("hello", rubric)
    with pytest.raises(DecisionAdapterError, match="JEV_API_KEY"):
        JevHttpAdapter(endpoint="https://jev.example.com/v1/eval").decide("hello", rubric)

    server, port, seen = _start_mock_server(
        lambda _p, _h, _b: {
            "results": [
                {"id": "architecture", "probability": 0.88},
                {"id": "clarity", "probability": 0.91},
            ]
        }
    )
    try:
        mock_token = "jev-" + "tok-" + "abc"
        adapter = build_decision_adapter(
            "jev",
            endpoint=f"http://127.0.0.1:{port}/v1/eval",
            api_key=mock_token,
        )
        result = adapter.decide("clean slice", rubric)
        assert result.provider == "jev"
        assert result.labels == {"architecture": "pass", "clarity": "pass"}
        assert seen[0][1].get("authorization") == f"Bearer {mock_token}"
    finally:
        server.shutdown()
        server.server_close()


def test_local_engine_adapter_contract_and_no_ollama() -> None:
    rubric = _mini_rubric()
    secret = "sk-" + "loc-" + "1234567890abcdef"
    server, port, seen = _start_mock_server(
        lambda _p, _h, _b: {
            "choices": [
                {
                    "message": {
                        "content": '```json\n{"architecture": "pass", "clarity": "fail"}\n```'
                    }
                }
            ]
        }
    )
    try:
        adapter = build_decision_adapter(
            "local-engine",
            endpoint=f"http://127.0.0.1:{port}/v1/chat/completions",
        )
        assert isinstance(adapter, LocalEngineAdapter)
        assert "11434" not in LocalEngineAdapter.DEFAULT_ENDPOINT
        result = adapter.decide(f"token={secret}", rubric)
        assert result.provider == "local-engine"
        assert result.model == "qwen4-mtplx"
        assert result.labels == {"architecture": "pass", "clarity": "fail"}
        assert result.confidences["architecture"] == 0.75
        sent = json.dumps(seen[0][2])
        assert secret not in sent
        assert "[REDACTED_" in sent
    finally:
        server.shutdown()
        server.server_close()


def test_command_adapter_contract() -> None:
    rubric = _mini_rubric()
    with pytest.raises(DecisionAdapterError, match="--predictor-cmd"):
        CommandPredictorAdapter(command="").decide("hello", rubric)
    script = 'import json; print(json.dumps({"architecture":"pass","clarity":"fail"}))'
    cmd = f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"
    adapter = build_decision_adapter("command", command=cmd)
    result = adapter.decide("sample", rubric)
    assert result.provider == "command"
    assert result.labels == {"architecture": "pass", "clarity": "fail"}


def test_swappable_providers_through_judge_eval_run_eval(tmp_path: Path) -> None:
    rubric = _mini_rubric()
    rubric_path = tmp_path / "rubric.json"
    rubric_path.write_text(json.dumps(rubric), encoding="utf-8")
    case_dir = tmp_path / "case_1"
    case_dir.mkdir()
    (case_dir / "artifact.md").write_text("clean port and adapter\n", encoding="utf-8")
    gold_path = tmp_path / "gold.jsonl"
    gold_path.write_text(
        json.dumps(
            {
                "case_id": "c1",
                "root": "case_1",
                "expected": {"architecture": "pass", "clarity": "pass"},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    def responder(path: str, _h: dict[str, str], _b: dict[str, Any]) -> dict[str, Any]:
        if path == "/v1/chat/completions":
            return {
                "choices": [{"message": {"content": '{"architecture":"pass","clarity":"pass"}'}}]
            }
        return {"answers": {"architecture": 0.9, "clarity": 0.95}}

    server, port, _seen = _start_mock_server(responder)
    try:
        for provider, path in (
            ("gemini-decisions", "/v1beta/decisions"),
            ("jev", "/v1/eval"),
            ("local-engine", "/v1/chat/completions"),
        ):
            adapter = build_decision_adapter(
                provider,
                endpoint=f"http://127.0.0.1:{port}{path}",
                api_key="mock-key",
            )
            report = run_eval(
                rubric_path,
                gold_path,
                predictor_fn=adapter_to_predictor(adapter, rubric),
            )
            assert report["verdict"] == "PASS"
            assert report["predictor"]["cmd"].startswith(f"{provider}:")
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
    assert "--provider gemini-decisions" in rendered
    assert "--gemini-decisions" not in rendered
    assert "/Users/" not in rendered
    assert "/home/" not in rendered
    committed = (_SACI_DIR / "GOLD_REVIEW.md").read_text(encoding="utf-8")
    assert rendered == committed
