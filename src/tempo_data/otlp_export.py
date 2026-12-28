"""Vendor-neutral OTLP/HTTP telemetry exporter behind ``TelemetryExportPort``."""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from pathlib import Path
from typing import Any, Protocol

from tempo_data.medallion import redact_text


class ExportConfigError(ValueError):
    """Fail-closed configuration error for OTLP export."""


class TelemetryExportPort(Protocol):
    def export(self, records: list[dict[str, Any]]) -> dict[str, Any]: ...


def redact_payload(value: Any) -> Any:
    """Recursively redact secrets and emails inside exportable payloads."""
    if isinstance(value, str):
        redacted, _ = redact_text(value)
        return redacted
    if isinstance(value, list):
        return [redact_payload(item) for item in value]
    if isinstance(value, dict):
        return {str(k): redact_payload(v) for k, v in value.items()}
    return value


def parse_otlp_headers(raw: str | None) -> dict[str, str]:
    """Parse standard ``OTEL_EXPORTER_OTLP_HEADERS`` (``k=v,k2=v2``)."""
    if not raw or not raw.strip():
        return {}
    headers: dict[str, str] = {}
    for pair in raw.split(","):
        pair = pair.strip()
        if not pair or "=" not in pair:
            continue
        key, val = pair.split("=", 1)
        if key.strip() and val.strip():
            headers[key.strip()] = val.strip()
    return headers


class OfflineJsonlExporter:
    """Zero-network sink writing redacted records to JSONL."""

    def __init__(self, out_path: Path | None = None) -> None:
        self.out_path = out_path

    def export(self, records: list[dict[str, Any]]) -> dict[str, Any]:
        sanitized = [redact_payload(r) for r in records]
        if self.out_path is not None:
            self.out_path.parent.mkdir(parents=True, exist_ok=True)
            body = "\n".join(json.dumps(r, sort_keys=True) for r in sanitized)
            self.out_path.write_text(body + ("\n" if body else ""), encoding="utf-8")
        return {
            "mode": "offline_noop" if self.out_path is None else "offline_jsonl",
            "count": len(sanitized),
        }


class OtlpHttpExporter:
    """Stdlib-only OTLP/HTTP JSON exporter (Datadog / Grafana / local collector ready)."""

    def __init__(self, endpoint: str, headers: dict[str, str], *, timeout_s: float = 10.0) -> None:
        if not endpoint.strip():
            raise ExportConfigError("OTEL_EXPORTER_OTLP_ENDPOINT is empty")
        if not headers:
            raise ExportConfigError(
                "OTEL_EXPORTER_OTLP_ENDPOINT is set without required OTEL_EXPORTER_OTLP_HEADERS"
            )
        self.endpoint = endpoint.strip()
        self.headers = dict(headers)
        self.timeout_s = timeout_s

    def export(self, records: list[dict[str, Any]]) -> dict[str, Any]:
        sanitized = [redact_payload(r) for r in records]
        envelope = {
            "resourceLogs": [
                {
                    "scopeLogs": [
                        {
                            "logRecords": [
                                {"body": {"stringValue": json.dumps(r, sort_keys=True)}}
                                for r in sanitized
                            ]
                        }
                    ]
                }
            ]
        }
        req_headers = {"Content-Type": "application/json", **self.headers}
        req = urllib.request.Request(
            self.endpoint,
            data=json.dumps(envelope).encode("utf-8"),
            headers=req_headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
            status = int(resp.status)
        return {"mode": "otlp_http", "count": len(sanitized), "status": status}


def build_exporter(
    *,
    env: dict[str, str] | None = None,
    offline_out: Path | None = None,
) -> TelemetryExportPort:
    """Construct an exporter from standard OTEL env vars; fail closed if headers missing."""
    source = env if env is not None else os.environ
    endpoint = source.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    if not endpoint:
        return OfflineJsonlExporter(offline_out)
    headers = parse_otlp_headers(source.get("OTEL_EXPORTER_OTLP_HEADERS"))
    return OtlpHttpExporter(endpoint, headers)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tempo-otlp-export")
    parser.add_argument("--input", type=Path, default=None, help="JSONL records to export")
    parser.add_argument("--offline-out", type=Path, default=None, help="offline JSONL sink")
    args = parser.parse_args(argv)
    records: list[dict[str, Any]] = []
    if args.input is not None and args.input.is_file():
        for line in args.input.read_text(encoding="utf-8").splitlines():
            if line.strip():
                records.append(json.loads(line))
    try:
        exporter = build_exporter(offline_out=args.offline_out)
        result = exporter.export(records)
    except ExportConfigError as exc:
        print(f"tempo-otlp-export: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
