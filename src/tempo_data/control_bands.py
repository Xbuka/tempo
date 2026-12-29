"""Deterministic Western Electric control-band evaluator (``bands/1``, zero LLM calls)."""

from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Any

import yaml

DEFAULT_BANDS: dict[str, Any] = {
    "schema_version": "bands/1",
    "owner_repo": "lago",
    "enforcement_repo": "tempo",
    "rules": {
        "detection": "deterministic_only",
        "baseline_window": "rolling_30d",
        "method": "western_electric",
        "incident_to_eval_required": True,
    },
    "metrics": [
        {
            "name": "ci_test_failure_rate",
            "tiers": {
                "1sigma": {"action": "log"},
                "2sigma": {"action": "diagnose_readonly"},
                "3sigma": {"action": "propose"},
            },
        },
        {
            "name": "defect_recurrence_rate",
            "tiers": {
                "1sigma": {"action": "log"},
                "2sigma": {"action": "diagnose_readonly"},
                "3sigma": {"action": "propose"},
            },
        },
        {
            "name": "post_deploy_5xx_rate",
            "tiers": {
                "1sigma": {"action": "log"},
                "2sigma": {"action": "diagnose_readonly"},
                "3sigma": {"action": "propose"},
            },
        },
        {
            "name": "owner_interventions_per_verified_change",
            "tiers": {
                "1sigma": {"action": "log"},
                "2sigma": {"action": "diagnose_readonly"},
                "3sigma": {"action": "propose"},
            },
        },
        {
            "name": "quota_per_verified_change",
            "tiers": {
                "1sigma": {"action": "log"},
                "2sigma": {"action": "diagnose_readonly"},
                "3sigma": {"action": "propose"},
            },
        },
    ],
}


def load_bands(path: Path | None = None) -> dict[str, Any]:
    """Load ``bands/1`` YAML from explicit path, env, sibling lago, or built-in default."""
    candidates: list[Path] = []
    if path is not None:
        candidates.append(path)
    env_path = os.environ.get("TEMPO_BANDS_PATH")
    if env_path:
        candidates.append(Path(env_path))
    candidates.append(Path(__file__).resolve().parents[3] / "lago" / "policies" / "bands.yaml")
    for cand in candidates:
        if cand.is_file():
            loaded = yaml.safe_load(cand.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and loaded.get("schema_version") == "bands/1":
                return loaded
            raise ValueError(f"invalid bands/1 policy at {cand}")
    return DEFAULT_BANDS


def evaluate_series(
    metric: str,
    baseline: list[float],
    current: float | None,
    policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate one metric value against rolling baseline using Western Electric rules.

    Every configured metric is lower-is-better, so only a rise can leave the band.
    An unmeasured ``current`` (``None``) is ``insufficient_data``, never zero.

    Conservative on empty/low-sample windows (``n < 2`` or ``std == 0``): returns
    ``insufficient_data`` without division-by-zero crashes.
    """
    active_policy = policy or DEFAULT_BANDS
    metric_spec = next(
        (m for m in active_policy.get("metrics", []) if m.get("name") == metric),
        None,
    )
    tiers = (metric_spec or {}).get("tiers") or {
        "1sigma": {"action": "log"},
        "2sigma": {"action": "diagnose_readonly"},
        "3sigma": {"action": "propose"},
    }
    clean = [float(v) for v in baseline if v is not None and math.isfinite(float(v))]
    n = len(clean)
    measured = current is not None and math.isfinite(float(current))
    if n < 2 or not measured:
        return {
            "metric": metric,
            "current": current if measured else None,
            "sample_size": n,
            "mean": round(clean[0], 6) if n == 1 else None,
            "stddev": None,
            "z_score": None,
            "tier": "insufficient_data",
            "action": "log",
            "incident_to_eval_required": False,
        }
    mean = sum(clean) / n
    variance = sum((x - mean) ** 2 for x in clean) / (n - 1)
    std = math.sqrt(variance)
    if std == 0.0:
        if current <= mean:
            tier, action, incident = "within_band", "log", False
            z = 0.0 if current == mean else None
        else:
            tier = "3sigma"
            action = str(tiers.get("3sigma", {}).get("action", "propose"))
            incident = bool(active_policy.get("rules", {}).get("incident_to_eval_required", True))
            z = None
        return {
            "metric": metric,
            "current": round(float(current), 6),
            "sample_size": n,
            "mean": round(mean, 6),
            "stddev": 0.0,
            "z_score": z,
            "tier": tier,
            "action": action,
            "incident_to_eval_required": incident,
        }
    z_score = (float(current) - mean) / std
    if z_score >= 3.0:
        tier = "3sigma"
        action = str(tiers.get("3sigma", {}).get("action", "propose"))
        incident = bool(active_policy.get("rules", {}).get("incident_to_eval_required", True))
    elif z_score >= 2.0:
        tier = "2sigma"
        action = str(tiers.get("2sigma", {}).get("action", "diagnose_readonly"))
        incident = False
    elif z_score >= 1.0:
        tier = "1sigma"
        action = str(tiers.get("1sigma", {}).get("action", "log"))
        incident = False
    else:
        tier = "within_band"
        action = "log"
        incident = False
    return {
        "metric": metric,
        "current": round(float(current), 6),
        "sample_size": n,
        "mean": round(mean, 6),
        "stddev": round(std, 6),
        "z_score": round(z_score, 4),
        "tier": tier,
        "action": action,
        "incident_to_eval_required": incident,
    }


def evaluate_all_bands(
    observations: dict[str, tuple[list[float], float | None]],
    policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate all configured control-band metrics deterministically."""
    active_policy = policy or DEFAULT_BANDS
    results = [
        evaluate_series(name, hist, cur, active_policy)
        for name, (hist, cur) in sorted(observations.items())
    ]
    any_3sigma = any(r["incident_to_eval_required"] for r in results)
    return {
        "schema_version": "bands_eval/1",
        "method": str(active_policy.get("rules", {}).get("method", "western_electric")),
        "detection": "deterministic_only",
        "incident_to_eval_required": any_3sigma,
        "metrics": results,
    }
