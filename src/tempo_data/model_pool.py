"""Model choice per pool, configured by environment.

``TEMPO_MODEL_<POOL>`` holds one model slug or a comma separated preference
list, for example ``TEMPO_MODEL_ARCH_REVIEWER``. Nothing is discovered or
guessed: an unset pool resolves to ``None`` and each caller keeps its own
offline or default behavior.
"""

from __future__ import annotations

import os

# Ported from hkit-core (quota/families.rs) so family exclusion stays as strict.
_ALIASES = {
    "claude": "anthropic",
    "anthropic": "anthropic",
    "gemini": "gemini",
    "google": "gemini",
    "argon": "gemini",
    "neon": "gemini",
    "hydrogen": "gemini",
    "openai": "openai",
    "codex": "openai",
    "gpt": "openai",
}
_HINTS = (
    (("claude", "opus", "sonnet", "haiku", "fable"), "anthropic"),
    (("gemini", "argon", "neon", "hydrogen", "gemma"), "gemini"),
    (("gpt-", "codex", "openai"), "openai"),
    (("deepseek",), "deepseek"),
    (("qwen",), "qwen"),
    (("glm",), "glm"),
    (("hy4", "hy3"), "hy"),
    (("nemotron",), "nvidia"),
    (("step-",), "stepfun"),
    (("minimax",), "minimax"),
    (("grok",), "xai"),
    (("llama", "muse"), "meta"),
    (("inkling",), "inkling"),
)


def model_family(model: str) -> str:
    """Family of a ``provider/slug`` model, from the slug first, then the provider."""
    slug = model.lower()
    for hints, family in _HINTS:
        if any(hint in slug for hint in hints):
            return family
    if any(slug.startswith(o) or f"/{o}" in slug for o in ("o3", "o4")):
        return "openai"
    return _ALIASES.get(slug.split("/", 1)[0], "other")


def _excluded(model: str, family: str) -> bool:
    if not family:
        return False
    target = _ALIASES.get(family, family)
    provider = model.lower().split("/", 1)[0]
    return (
        family in model.lower()
        or model_family(model) == target
        or _ALIASES.get(provider, provider) == target
    )


def resolve(pool: str, exclude_family: str | None = None) -> str | None:
    """First configured model of ``pool`` outside ``exclude_family``."""
    raw = os.environ.get(f"TEMPO_MODEL_{pool.upper()}", "")
    family = (exclude_family or "").strip().lower()
    for model in (part.strip() for part in raw.split(",")):
        if model and not _excluded(model, family):
            return model
    return None
