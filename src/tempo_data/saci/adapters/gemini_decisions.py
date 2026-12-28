"""Google AI Studio Gemini Decisions API adapter (pure stdlib HTTP, zero vendor SDK).

Evaluates typed closed-set ``noul`` (yes/no) rubric questions in one prefill pass
with zero output tokens billed (``gemini-decision-2``). Redacts input centrally
via ``sanitize_input`` and never logs or echoes ``GEMINI_API_KEY``.
"""

from __future__ import annotations

import json
import os
import urllib.request
from typing import Any

from tempo_data.saci.port import (
    DecisionAdapterError,
    DecisionResult,
    parse_calibrated_response,
    rubric_noul_questions,
    sanitize_input,
)


class GeminiDecisionsAdapter:
    """``DecisionPort`` backed by ``POST /v1beta/decisions`` with ``x-goog-api-key``."""

    provider: str = "gemini-decisions"
    DEFAULT_ENDPOINT: str = "https://generativelanguage.googleapis.com/v1beta/decisions"
    DEFAULT_MODEL: str = "gemini-decision-2"

    def __init__(
        self,
        *,
        model: str = DEFAULT_MODEL,
        endpoint: str = DEFAULT_ENDPOINT,
        api_key: str | None = None,
        timeout_s: float = 15.0,
        pass_threshold: float = 0.5,
    ) -> None:
        self.model = model
        self.endpoint = endpoint
        self._api_key = api_key
        self.timeout_s = timeout_s
        self.pass_threshold = pass_threshold

    def build_payload(self, input_text: str, rubric: dict[str, Any]) -> dict[str, Any]:
        """Build a redacted ``/v1beta/decisions`` payload mapping dimensions to ``noul``."""
        return {
            "model": self.model,
            "input": sanitize_input(input_text),
            "questions": rubric_noul_questions(rubric),
        }

    def decide(self, input_text: str, rubric: dict[str, Any]) -> DecisionResult:
        raw_key = (
            self._api_key if self._api_key is not None else os.environ.get("GEMINI_API_KEY", "")
        )
        key = raw_key.strip()
        if not key:
            raise DecisionAdapterError("GEMINI_API_KEY is required for provider 'gemini-decisions'")
        payload = self.build_payload(input_text, rubric)
        dim_ids = [str(dim["id"]) for dim in rubric["dimensions"]]
        req = urllib.request.Request(
            self.endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": key,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                raw_body = resp.read().decode("utf-8")
        except OSError as exc:
            raise DecisionAdapterError(
                f"gemini-decisions request failed: {type(exc).__name__}"
            ) from exc
        try:
            parsed = json.loads(raw_body)
        except ValueError as exc:
            raise DecisionAdapterError("gemini-decisions returned invalid JSON") from exc
        labels, confs = parse_calibrated_response(
            parsed, dim_ids, pass_threshold=self.pass_threshold
        )
        return DecisionResult(
            labels=labels,
            confidences=confs,
            provider=self.provider,
            model=self.model,
        )
