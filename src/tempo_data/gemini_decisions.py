"""Pure-stdlib adapter for Google AI Studio's Gemini Decisions API (zero vendor SDK).

Evaluates typed closed-set ``noul`` (yes/no) rubric questions in a single prefill pass
with zero output tokens billed (``gemini-decision-2``). Redacts input text prior to
sending and never logs or echoes ``GEMINI_API_KEY``.
"""

from __future__ import annotations

import json
import os
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tempo_data.medallion import redact_text

DEFAULT_DECISIONS_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/decisions"
DEFAULT_DECISIONS_MODEL = "gemini-decision-2"
_PROBABILITY_KEYS = ("probability", "yes_probability", "score", "confidence", "value")


class DecisionsError(ValueError):
    """Fail-closed error from Gemini Decisions API config or response parsing."""


def build_decisions_payload(
    input_text: str,
    rubric: dict[str, Any],
    *,
    model: str = DEFAULT_DECISIONS_MODEL,
) -> dict[str, Any]:
    """Build a redacted ``/v1beta/decisions`` request mapping rubric dimensions to ``noul``."""
    redacted, _ = redact_text(str(input_text))
    questions: dict[str, dict[str, str]] = {}
    for dim in rubric.get("dimensions", []):
        dim_id = str(dim["id"])
        desc = str(dim.get("description") or "").strip()
        questions[dim_id] = {
            "type": "noul",
            "instructions": f"Does this artifact PASS the '{dim_id}' criterion? {desc}".strip(),
        }
    if not questions:
        raise DecisionsError("rubric contains zero dimensions")
    return {
        "model": model,
        "input": redacted,
        "questions": questions,
    }


def _extract_prob(entry: Any) -> float | None:
    if isinstance(entry, bool):
        return 1.0 if entry else 0.0
    if isinstance(entry, (int, float)):
        val = float(entry)
        return val if val == val else None
    if isinstance(entry, dict):
        for key in _PROBABILITY_KEYS:
            raw = entry.get(key)
            if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                val = float(raw)
                return val if val == val else None
    return None


def _collect_items(body: dict[str, Any]) -> dict[str, Any]:
    for container_key in ("answers", "decisions", "results"):
        container = body.get(container_key)
        if isinstance(container, dict):
            return {str(k): v for k, v in container.items()}
        if isinstance(container, list):
            mapped: dict[str, Any] = {}
            for item in container:
                if isinstance(item, dict) and item.get("id") is not None:
                    mapped[str(item["id"])] = item
            return mapped
    return {}


def parse_decisions_response(
    body: dict[str, Any],
    dimension_ids: list[str],
    *,
    pass_threshold: float = 0.5,
) -> tuple[dict[str, str], dict[str, float]]:
    """Parse calibrated probabilities into ``(labels, confidences)`` fail-closed."""
    if not isinstance(body, dict):
        raise DecisionsError("decisions response must be a JSON object")
    items = _collect_items(body)
    labels: dict[str, str] = {}
    confidences: dict[str, float] = {}
    for dim_id in dimension_ids:
        if dim_id not in items:
            raise DecisionsError(f"decisions response missing dimension '{dim_id}'")
        prob = _extract_prob(items[dim_id])
        if prob is None:
            raise DecisionsError(f"decisions response missing numeric probability for '{dim_id}'")
        clamped = max(0.0, min(1.0, prob))
        confidences[dim_id] = round(clamped, 4)
        labels[dim_id] = "pass" if clamped >= pass_threshold else "fail"
    return labels, confidences


def call_gemini_decisions(
    input_text: str,
    rubric: dict[str, Any],
    *,
    api_key: str | None = None,
    endpoint: str = DEFAULT_DECISIONS_ENDPOINT,
    model: str = DEFAULT_DECISIONS_MODEL,
    timeout_s: float = 15.0,
    pass_threshold: float = 0.5,
) -> tuple[dict[str, str], dict[str, float]]:
    """Invoke Gemini Decisions API via stdlib HTTP with ``x-goog-api-key`` auth."""
    key = (api_key if api_key is not None else os.environ.get("GEMINI_API_KEY", "")).strip()
    if not key:
        raise DecisionsError("GEMINI_API_KEY is required for --gemini-decisions")
    payload = build_decisions_payload(input_text, rubric, model=model)
    dim_ids = [str(dim["id"]) for dim in rubric["dimensions"]]
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": key,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw_body = resp.read().decode("utf-8")
    except OSError as exc:
        raise DecisionsError(f"Gemini Decisions request failed: {type(exc).__name__}") from exc
    try:
        parsed = json.loads(raw_body)
    except ValueError as exc:
        raise DecisionsError("Gemini Decisions returned invalid JSON") from exc
    return parse_decisions_response(parsed, dim_ids, pass_threshold=pass_threshold)


def make_gemini_decisions_predictor(
    rubric: dict[str, Any],
    *,
    endpoint: str = DEFAULT_DECISIONS_ENDPOINT,
    model: str = DEFAULT_DECISIONS_MODEL,
    api_key: str | None = None,
    pass_threshold: float = 0.5,
    timeout_s: float = 15.0,
) -> Callable[[dict[str, Any]], dict[str, str]]:
    """Build a ``judge_eval`` predictor callable reading ``case['root'] / 'artifact.md'``."""

    def predict(case: dict[str, Any]) -> dict[str, str]:
        artifact = Path(case["root"]) / "artifact.md"
        if not artifact.is_file():
            artifact = Path(case["root"]) / "artifact"
        text = artifact.read_text(encoding="utf-8", errors="replace")
        labels, _confs = call_gemini_decisions(
            text,
            rubric,
            api_key=api_key,
            endpoint=endpoint,
            model=model,
            timeout_s=timeout_s,
            pass_threshold=pass_threshold,
        )
        return labels

    predict.cmd = f"gemini-decisions:{model}"  # type: ignore[attr-defined]
    return predict
