"""Hexagonal Port & registry for pluggable ``saci`` decision providers (pure domain).

Zero HTTP, subprocess, or vendor SDK imports live here. All external providers
implement ``DecisionPort`` inside ``tempo_data.saci.adapters`` and are selected
uniformly via ``--provider``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, TypeVar, runtime_checkable

from tempo_data.medallion import redact_text

PROVIDERS: tuple[str, ...] = (
    "gemini-decisions",
    "jev",
    "local-engine",
    "command",
    "agy",
    "codex",
)
_PROBABILITY_KEYS = ("noul", "probability", "yes_probability", "score", "confidence", "value")


class DecisionAdapterError(ValueError):
    """Fail-closed error from decision adapter configuration, IO, or response parsing."""


class DecisionUnavailableError(DecisionAdapterError):
    """The engine gave no answer at all: missing, crashed, timed out or out of quota."""


_Engine = TypeVar("_Engine")
_Answer = TypeVar("_Answer")


def with_reserve(
    primary: _Engine, reserve: _Engine | None, call: Callable[[_Engine], _Answer]
) -> tuple[_Answer, _Engine]:
    """Ask the primary engine, and the reserve only when the primary gave no answer.

    A bad or refused answer is never retried elsewhere, so the reserve cannot be used
    to shop for a second opinion.
    """
    try:
        return call(primary), primary
    except DecisionUnavailableError as first:
        if reserve is None:
            raise
        try:
            return call(reserve), reserve
        except DecisionAdapterError as exc:
            # The report is published, so it says why both engines were asked and failed.
            raise type(exc)(
                f"{exc} (asked because the first engine gave no answer: {first})"
            ) from exc


@dataclass(frozen=True)
class DecisionResult:
    """Normalized calibrated output from any ``DecisionPort`` adapter."""

    labels: dict[str, str]
    confidences: dict[str, float]
    provider: str
    model: str


@runtime_checkable
class DecisionPort(Protocol):
    """Swappable port evaluating qualitative rubric dimensions over redacted text."""

    provider: str
    model: str

    def decide(self, input_text: str, rubric: dict[str, Any]) -> DecisionResult:
        """Return validated labels and confidences for every rubric dimension."""


def sanitize_input(input_text: str) -> str:
    """Redact secrets and PII centrally before any adapter sees artifact text."""
    redacted, _ = redact_text(str(input_text))
    return redacted


def rubric_noul_questions(
    rubric: dict[str, Any],
    *,
    include_criteria: bool = False,
) -> dict[str, dict[str, Any]]:
    """Map rubric dimensions to typed closed-set ``noul`` (yes/no) questions."""
    questions: dict[str, dict[str, Any]] = {}
    for dim in rubric.get("dimensions", []):
        dim_id = str(dim["id"])
        desc = str(dim.get("description") or "").strip()
        if include_criteria:
            entry: dict[str, Any] = {
                "type": "noul",
                "instructions": (
                    f"Does this artifact PASS the '{dim_id}' criterion "
                    f"(no violation or defect on '{dim_id}')? {desc}"
                ).strip(),
            }
            params = dim.get("params")
            custom = params.get("criteria") if isinstance(params, dict) else None
            if (
                isinstance(custom, dict)
                and isinstance(custom.get("true"), str)
                and custom["true"].strip()
                and isinstance(custom.get("false"), str)
                and custom["false"].strip()
            ):
                entry["criteria"] = {
                    "true": custom["true"].strip(),
                    "false": custom["false"].strip(),
                }
            else:
                entry["criteria"] = {
                    "true": (
                        f"Artifact is sound or neutral on '{dim_id}' with no violation, "
                        f"anti-pattern, or defect regarding: {desc}"
                    ).strip(),
                    "false": (
                        f"Artifact exhibits a concrete violation, anti-pattern, "
                        f"or unsound defect regarding: {desc}"
                    ).strip(),
                }
            questions[dim_id] = entry
        else:
            questions[dim_id] = {
                "type": "noul",
                "instructions": f"Does this artifact PASS the '{dim_id}' criterion? {desc}".strip(),
            }
    if not questions:
        raise DecisionAdapterError("rubric contains zero dimensions")
    return questions


def extract_probability(entry: Any) -> float | None:
    """Extract a numeric probability from scalar or dict answer payloads."""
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


def collect_answer_items(body: dict[str, Any]) -> dict[str, Any]:
    """Normalize dict or list-of-id answer containers."""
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


def parse_calibrated_response(
    body: dict[str, Any],
    dimension_ids: list[str],
    *,
    pass_threshold: float = 0.5,
) -> tuple[dict[str, str], dict[str, float]]:
    """Parse calibrated probabilities into ``(labels, confidences)`` fail-closed."""
    if not isinstance(body, dict):
        raise DecisionAdapterError("decision response must be a JSON object")
    items = collect_answer_items(body)
    labels: dict[str, str] = {}
    confidences: dict[str, float] = {}
    for dim_id in dimension_ids:
        if dim_id not in items:
            raise DecisionAdapterError(f"decision response missing dimension '{dim_id}'")
        prob = extract_probability(items[dim_id])
        if prob is None:
            raise DecisionAdapterError(
                f"decision response missing numeric probability for '{dim_id}'"
            )
        clamped = max(0.0, min(1.0, prob))
        confidences[dim_id] = round(clamped, 4)
        labels[dim_id] = "pass" if clamped >= pass_threshold else "fail"
    return labels, confidences


def validate_decision_labels(
    payload: dict[str, Any],
    rubric: dict[str, Any],
) -> dict[str, str]:
    """Fail-closed validation ensuring every rubric dimension has a permitted label."""
    if not isinstance(payload, dict):
        raise DecisionAdapterError("decision labels payload must be a JSON object")
    validated: dict[str, str] = {}
    for dim in rubric.get("dimensions", []):
        dim_id = str(dim["id"])
        if dim_id not in payload:
            raise DecisionAdapterError(f"decision response missing dimension '{dim_id}'")
        label = str(payload[dim_id]).strip().lower()
        allowed = [str(x) for x in dim.get("labels", [])]
        if label not in allowed:
            raise DecisionAdapterError(
                f"decision label {label!r} for '{dim_id}' not in allowed {allowed}"
            )
        validated[dim_id] = label
    if not validated:
        raise DecisionAdapterError("rubric contains zero dimensions")
    return validated


def build_decision_adapter(
    provider: str,
    *,
    model: str | None = None,
    endpoint: str | None = None,
    api_key: str | None = None,
    command: str | None = None,
    timeout_s: float = 15.0,
    pass_threshold: float | None = None,
) -> DecisionPort:
    """Instantiate a configured ``DecisionPort`` adapter by provider name."""
    name = provider.strip().lower()
    if name == "gemini-decisions":
        from tempo_data.saci.adapters.gemini_decisions import GeminiDecisionsAdapter

        return GeminiDecisionsAdapter(
            model=model or GeminiDecisionsAdapter.DEFAULT_MODEL,
            endpoint=endpoint or GeminiDecisionsAdapter.DEFAULT_ENDPOINT,
            api_key=api_key,
            timeout_s=timeout_s,
            pass_threshold=0.5 if pass_threshold is None else pass_threshold,
        )
    if name == "agy":
        from tempo_data.saci.adapters.agy_review import AgyReviewAdapter

        return AgyReviewAdapter(model=model or AgyReviewAdapter.DEFAULT_MODEL)
    if name == "codex":
        from tempo_data.saci.adapters.codex_review import CodexReviewAdapter

        return CodexReviewAdapter(model=model or CodexReviewAdapter.DEFAULT_MODEL)
    if name == "jev":
        from tempo_data.saci.adapters.jev_http import JevHttpAdapter

        return JevHttpAdapter(
            model=model or JevHttpAdapter.DEFAULT_MODEL,
            endpoint=endpoint,
            api_key=api_key,
            timeout_s=timeout_s,
            pass_threshold=(
                JevHttpAdapter.DEFAULT_PASS_THRESHOLD if pass_threshold is None else pass_threshold
            ),
        )
    if name == "local-engine":
        from tempo_data.saci.adapters.local_engine import LocalEngineAdapter

        return LocalEngineAdapter(
            model=model or LocalEngineAdapter.DEFAULT_MODEL,
            endpoint=endpoint or LocalEngineAdapter.DEFAULT_ENDPOINT,
            api_key=api_key,
            timeout_s=timeout_s,
        )
    if name == "command":
        from tempo_data.saci.adapters.command import CommandPredictorAdapter

        return CommandPredictorAdapter(
            command=command or "",
            timeout_s=timeout_s,
        )
    raise DecisionAdapterError(
        f"unknown decision provider {provider!r}; expected one of {', '.join(PROVIDERS)}"
    )


def adapter_to_predictor(
    adapter: DecisionPort,
    rubric: dict[str, Any],
) -> Callable[[dict[str, Any]], dict[str, str]]:
    """Adapt any ``DecisionPort`` to ``judge_eval``'s case-predictor callable."""

    def predict(case: dict[str, Any]) -> dict[str, str]:
        case_root = Path(case["root"])
        artifact = case_root / "artifact.md"
        if not artifact.is_file():
            artifact = case_root / "artifact"
        text = artifact.read_text(encoding="utf-8", errors="replace") if artifact.is_file() else ""
        decide_with_cwd = getattr(adapter, "decide_with_cwd", None)
        if callable(decide_with_cwd):
            result: DecisionResult = decide_with_cwd(text, rubric, cwd=case_root)
        else:
            result = adapter.decide(text, rubric)
        return result.labels

    predict.cmd = f"{adapter.provider}:{adapter.model}"  # type: ignore[attr-defined]
    return predict
