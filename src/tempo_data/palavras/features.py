"""Pre-task features for the Decision Ladder.

Only facts known before the task runs are used. Session outcome counters
(errors, thrash, rework) are consequences of the run and would leak the label.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

FEATURES = (
    "tier_local",
    "tier_cheap",
    "log_prompt_chars",
    "log_title_chars",
    "kw_fix",
    "kw_design",
    "kw_test",
    "dispatched_worker",
    "dir_prior_fail",
    "model_prior_fail",
)

LOCAL_MARKERS = ("mtplx", "llmh", "capoeira", "mlx")
CHEAP_MARKERS = ("flash", "free", "mini", "haiku", "coder", "luna")
_PRIOR_WEIGHT = 5.0

_FIX = re.compile(r"\b(fix|bug|fail|error|regress)", re.I)
_DESIGN = re.compile(r"\b(design|architect|spec|review|plan|refactor)", re.I)
_TEST = re.compile(r"\b(test|verify|assert)", re.I)
_HEAD = re.compile(r"^dir=(?P<dir>.*?) outcome=(?P<outcome>\w+) title=(?P<title>.*)$")
_LABELED_HEAD = r"^dir=.*? outcome=(succeeded|failed) title="


def model_slug(model: str) -> str:
    """Normalize the OpenCode JSON model descriptor to ``provider/id``."""
    if model.startswith("{"):
        try:
            data = json.loads(model)
        except json.JSONDecodeError:
            return "unknown"
        ident = data.get("id") or "unknown"
        provider = data.get("providerID") or "unknown"
        return ident if "/" in ident else f"{provider}/{ident}"
    return model or "unknown"


def tier_of(slug: str) -> str:
    """Map a model slug to a routing tier."""
    low = slug.lower()
    if any(m in low for m in LOCAL_MARKERS):
        return "local_capoeira"
    if any(m in low for m in CHEAP_MARKERS):
        return "cheap_frontier"
    return "strong_frontier"


@dataclass(frozen=True)
class Session:
    """One labeled session reduced to decision-time facts plus its outcome."""

    timestamp: str
    model: str
    directory: str
    title: str
    prompt: str
    success: int


def parse_session(row: dict[str, Any]) -> Session | None:
    """Parse a Gold ``labeled_sessions`` row; ``None`` when it carries no success label."""
    lines = str(row.get("content_redacted") or "").split("\n")
    head = _HEAD.match(lines[0])
    if head is None or head["outcome"] not in ("succeeded", "failed"):
        return None
    prompt = ""
    for i, line in enumerate(lines[1:], start=1):
        if line.startswith("[PROMPT]"):
            rest = [line[len("[PROMPT]") :]]
            for follow in lines[i + 1 :]:
                if follow.startswith("["):
                    break
                rest.append(follow)
            prompt = "\n".join(rest).strip()
            break
    return Session(
        timestamp=str(row.get("timestamp_utc") or ""),
        model=model_slug(str(row.get("model") or "")),
        directory=head["dir"],
        title=head["title"],
        prompt=prompt,
        success=1 if head["outcome"] == "succeeded" else 0,
    )


def write_labeled_sessions(conn: Any, silver: Path, dest: Path) -> None:
    """Write every outcome-labeled Silver record to Gold, painless ones included.

    ``session_signals`` keeps only friction, which would train the router on a
    sample biased against the tiers that succeed quietly.
    """
    conn.execute(
        f"COPY (SELECT * FROM read_parquet('{silver.as_posix()}') "
        "WHERE regexp_matches(split_part(content_redacted, chr(10), 1), "
        f"'{_LABELED_HEAD}') ORDER BY record_id) TO '{dest.as_posix()}' (FORMAT PARQUET)"
    )


@dataclass
class Priors:
    """Smoothed failure rates seen so far; unknown keys return the global rate."""

    total: int = 0
    failed: int = 0
    dirs: dict[str, list[int]] = field(default_factory=dict)
    models: dict[str, list[int]] = field(default_factory=dict)

    def base_rate(self) -> float:
        return self.failed / self.total if self.total else 0.5

    def rate(self, table: dict[str, list[int]], key: str) -> float:
        failed, total = table.get(key, [0, 0])
        return (failed + _PRIOR_WEIGHT * self.base_rate()) / (total + _PRIOR_WEIGHT)

    def add(self, session: Session) -> None:
        miss = 1 - session.success
        self.total += 1
        self.failed += miss
        for table, key in ((self.dirs, session.directory), (self.models, session.model)):
            entry = table.setdefault(key, [0, 0])
            entry[0] += miss
            entry[1] += 1


def vector(
    *, tier: str, model: str, directory: str, title: str, prompt: str, priors: Priors
) -> list[float]:
    """Feature vector in ``FEATURES`` order."""
    text = f"{title}\n{prompt}"
    return [
        float(tier == "local_capoeira"),
        float(tier == "cheap_frontier"),
        math.log1p(len(prompt)),
        math.log1p(len(title)),
        float(bool(_FIX.search(text))),
        float(bool(_DESIGN.search(text))),
        float(bool(_TEST.search(text))),
        float("dispatched worker" in prompt.lower()),
        priors.rate(priors.dirs, directory),
        priors.rate(priors.models, model),
    ]


def build_dataset(sessions: Iterable[Session]) -> tuple[list[list[float]], list[int], Priors]:
    """Walk sessions in time order so each prior only sees earlier sessions."""
    priors = Priors()
    xs: list[list[float]] = []
    ys: list[int] = []
    for s in sorted(sessions, key=lambda item: item.timestamp):
        xs.append(
            vector(
                tier=tier_of(s.model),
                model=s.model,
                directory=s.directory,
                title=s.title,
                prompt=s.prompt,
                priors=priors,
            )
        )
        ys.append(s.success)
        priors.add(s)
    return xs, ys, priors
