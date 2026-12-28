"""Calibrated HTTP adapter for JEV / Clef decision endpoints (pure stdlib HTTP)."""

from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
from typing import Any

from tempo_data.saci.port import (
    DecisionAdapterError,
    DecisionResult,
    parse_calibrated_response,
    rubric_noul_questions,
    sanitize_input,
)

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _is_loopback(endpoint: str) -> bool:
    host = (urllib.parse.urlparse(endpoint).hostname or "").lower()
    return host in _LOOPBACK_HOSTS


class JevHttpAdapter:
    """``DecisionPort`` for OpenCode Console System One / JEV calibrated HTTP endpoints."""

    provider: str = "jev"
    DEFAULT_ENDPOINT: str = "https://opencode.ai/inference/systemone/v1/systemone"
    DEFAULT_MODEL: str = "jev-1.13-free"
    DEFAULT_PASS_THRESHOLD: float = 0.6

    def __init__(
        self,
        *,
        model: str = DEFAULT_MODEL,
        endpoint: str | None = None,
        api_key: str | None = None,
        timeout_s: float = 15.0,
        pass_threshold: float = DEFAULT_PASS_THRESHOLD,
    ) -> None:
        explicit_endpoint = (endpoint or "").strip()
        resolved_endpoint = (
            explicit_endpoint or os.environ.get("JEV_ENDPOINT", "").strip() or self.DEFAULT_ENDPOINT
        )
        self.model = model
        self.endpoint = resolved_endpoint
        self._api_key = api_key
        self.timeout_s = timeout_s
        self.pass_threshold = pass_threshold

    def build_headers(self, endpoint: str, key: str) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "tempo-saci/0.1",
        }
        if not key:
            return headers
        host = (urllib.parse.urlparse(endpoint).hostname or "").lower()
        if host.endswith("googleapis.com"):
            headers["x-goog-api-key"] = key
        else:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def decide(self, input_text: str, rubric: dict[str, Any]) -> DecisionResult:
        if self._api_key is not None:
            key = self._api_key.strip()
        else:
            key = (
                os.environ.get("JEV_API_KEY", "").strip()
                or os.environ.get("OPENCODE_API_KEY", "").strip()
            )
        if not key and not _is_loopback(self.endpoint):
            raise DecisionAdapterError(
                "JEV_API_KEY or OPENCODE_API_KEY is required for non-loopback provider 'jev'"
            )
        payload = {
            "model": self.model,
            "state": sanitize_input(input_text),
            "questions": rubric_noul_questions(rubric, include_criteria=True),
        }
        dim_ids = [str(dim["id"]) for dim in rubric["dimensions"]]
        req = urllib.request.Request(
            self.endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers=self.build_headers(self.endpoint, key),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                raw_body = resp.read().decode("utf-8")
        except OSError as exc:
            raise DecisionAdapterError(f"jev request failed: {type(exc).__name__}") from exc
        try:
            parsed = json.loads(raw_body)
        except ValueError as exc:
            raise DecisionAdapterError("jev returned invalid JSON") from exc
        labels, confs = parse_calibrated_response(
            parsed, dim_ids, pass_threshold=self.pass_threshold
        )
        return DecisionResult(
            labels=labels,
            confidences=confs,
            provider=self.provider,
            model=self.model,
        )
