"""External CLI command adapter implementing ``DecisionPort``."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from tempo_data.saci.port import (
    DecisionAdapterError,
    DecisionResult,
    sanitize_input,
    validate_decision_labels,
)


class CommandPredictorAdapter:
    """``DecisionPort`` delegating evaluation to an external CLI command printing JSON."""

    provider: str = "command"

    def __init__(self, *, command: str, timeout_s: float = 120.0) -> None:
        self.command = command.strip()
        self.model = self.command or "external"
        self.timeout_s = timeout_s

    def decide_with_cwd(
        self,
        input_text: str,
        rubric: dict[str, Any],
        *,
        cwd: Path | None = None,
    ) -> DecisionResult:
        if not self.command:
            raise DecisionAdapterError("--predictor-cmd is required for provider 'command'")
        redacted = sanitize_input(input_text)
        try:
            done = subprocess.run(
                self.command,
                shell=True,
                input=redacted,
                cwd=cwd,
                capture_output=True,
                text=True,
                check=False,
                timeout=self.timeout_s,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise DecisionAdapterError(f"command predictor failed: {type(exc).__name__}") from exc
        if done.returncode != 0:
            raise DecisionAdapterError(f"command predictor exited {done.returncode}")
        try:
            payload = json.loads(done.stdout)
        except ValueError as exc:
            raise DecisionAdapterError("command predictor returned invalid JSON") from exc
        labels = validate_decision_labels(payload, rubric)
        confs = {dim_id: 1.0 for dim_id in labels}
        return DecisionResult(
            labels=labels,
            confidences=confs,
            provider=self.provider,
            model=self.model,
        )

    def decide(self, input_text: str, rubric: dict[str, Any]) -> DecisionResult:
        return self.decide_with_cwd(input_text, rubric, cwd=None)
