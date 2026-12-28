"""Offline and local-mock-HTTP contract tests for TelemetryExportPort / OTLP exporter."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tempo_data.otlp_export import ExportConfigError, build_exporter


def test_offline_noop_and_missing_headers_fail_closed(tmp_path: Path) -> None:
    secret = "sk-" + "otlp-" + "1234567890abcdef"
    exp = build_exporter(env={})
    res = exp.export([{"msg": f"hello {secret}"}])
    assert res["mode"] == "offline_noop" and res["count"] == 1

    out_jsonl = tmp_path / "export.jsonl"
    exp_file = build_exporter(env={}, offline_out=out_jsonl)
    res_file = exp_file.export([{"msg": f"contact user@example.com key={secret}"}])
    assert res_file["mode"] == "offline_jsonl"
    body = out_jsonl.read_text(encoding="utf-8")
    assert secret not in body
    assert "user@example.com" not in body
    assert "[REDACTED_" in body

    with pytest.raises(ExportConfigError, match="OTEL_EXPORTER_OTLP_HEADERS"):
        build_exporter(env={"OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4318/v1/logs"})


def test_otlp_http_export_against_local_mock_server() -> None:
    received: list[tuple[str, dict[str, str], str]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            received.append((self.path, dict(self.headers.items()), raw))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        secret = "ghp_" + "mock1234567890abcdef"
        exp = build_exporter(
            env={
                "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{port}/v1/logs",
                "OTEL_EXPORTER_OTLP_HEADERS": "DD-API-KEY=mock-header-value",
            }
        )
        res = exp.export([{"msg": f"leak={secret} mail=dev@example.com"}])
        assert res["mode"] == "otlp_http" and res["status"] == 200
        assert len(received) == 1
        path, headers, raw = received[0]
        assert path == "/v1/logs"
        assert headers.get("Dd-Api-Key") or headers.get("DD-API-KEY")
        assert secret not in raw
        assert "dev@example.com" not in raw
        assert "[REDACTED_" in raw
        parsed = json.loads(raw)
        assert "resourceLogs" in parsed
    finally:
        server.shutdown()
        server.server_close()
