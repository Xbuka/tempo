"""Model choice per pool, configured by environment.

``TEMPO_MODEL_<POOL>`` holds one model slug or a comma separated preference
list, for example ``TEMPO_MODEL_ARCH_REVIEWER``. Nothing is discovered or
guessed: an unset pool resolves to ``None`` and each caller keeps its own
offline or default behavior.
"""

from __future__ import annotations

import os


def resolve(pool: str, exclude_family: str | None = None) -> str | None:
    """First configured model of ``pool`` outside ``exclude_family``."""
    raw = os.environ.get(f"TEMPO_MODEL_{pool.upper()}", "")
    family = (exclude_family or "").strip().lower()
    for model in (part.strip() for part in raw.split(",")):
        if model and not (family and family in model.lower()):
            return model
    return None
