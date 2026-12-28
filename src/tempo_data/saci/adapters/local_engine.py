"""Local Boiuna inference engine adapter (``llm-homelab`` / ``capoeira``, zero Ollama).

Targets Boiuna's own OpenAI-compatible HTTP endpoint at ``$0`` marginal cost per
attempt (default loopback ``http://127.0.0.1:8011/v1/chat/completions``).
"""

from __future__ import annotations

import json
import os
import re
import urllib.request
from typing import Any

from tempo_data.saci.port import (
    DecisionAdapterError,
    DecisionResult,
    sanitize_input,
    validate_decision_labels,
)

_FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL)
_DEFAULT_CONFIDENCE = 0.75


def _strip_json_fences(raw: str) -> str:
    text = raw.strip()
    match = _FENCE_RE.match(text)
    return match.group(1).strip() if match else text


class LocalEngineAdapter:
    """``DecisionPort`` backed by Boiuna's own OpenAI-compatible engine (no Ollama)."""

    provider: str = "local-engine"
    DEFAULT_ENDPOINT: str = "http://127.0.0.1:8011/v1/chat/completions"
    DEFAULT_MODEL: str = "qwen4-mtplx"

    def __init__(
        self,
        *,
        model: str = DEFAULT_MODEL,
        endpoint: str = DEFAULT_ENDPOINT,
        api_key: str | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        self.model = model
        self.endpoint = endpoint
        self._api_key = api_key
        self.timeout_s = timeout_s

    def _build_prompt(self, input_text: str, rubric: dict[str, Any]) -> str:
        dims = [
            f"- {dim['id']}: allowed={dim['labels']} — {dim.get('description', '')}"
            for dim in rubric.get("dimensions", [])
        ]
        redacted = sanitize_input(input_text)
        return (
            "Evaluate the artifact against every rubric dimension below. "
            "Respond ONLY with a valid JSON object mapping each dimension id to its label.\n\n"
            "Dimensions:\n" + "\n".join(dims) + f"\n\nArtifact:\n{redacted}"
        )

    def decide(self, input_text: str, rubric: dict[str, Any]) -> DecisionResult:
        if not rubric.get("dimensions"):
            raise DecisionAdapterError("rubric contains zero dimensions")
        payload = {
            "model": self.model,
            "temperature": 0.0,
            "messages": [
                {
                    "role": "system",
                    "content": "You are a strict rubric judge. Output JSON only.",
                },
                {"role": "user", "content": self._build_prompt(input_text, rubric)},
            ],
        }
        headers = {"Content-Type": "application/json"}
        raw_key = (
            self._api_key if self._api_key is not None else os.environ.get("LOCAL_ENGINE_KEY", "")
        )
        if raw_key.strip():
            headers["Authorization"] = f"Bearer {raw_key.strip()}"
        req = urllib.request.Request(
            self.endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                raw_body = resp.read().decode("utf-8")
        except OSError as exc:
            raise DecisionAdapterError(
                f"local-engine request failed: {type(exc).__name__}"
            ) from exc
        try:
            envelope = json.loads(raw_body)
            content = envelope["choices"][0]["message"]["content"]
            label_obj = json.loads(_strip_json_fences(str(content)))
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise DecisionAdapterError("local-engine returned invalid completion JSON") from exc
        labels = validate_decision_labels(label_obj, rubric)
        confs = {dim_id: _DEFAULT_CONFIDENCE for dim_id in labels}
        return DecisionResult(
            labels=labels,
            confidences=confs,
            provider=self.provider,
            model=self.model,
        )
