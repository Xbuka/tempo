"""Which agent stores the backup reads. Every source is opened read-only."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from tempo_data.medallion import (
    DEFAULT_AGY_BRAIN,
    DEFAULT_CLAUDE_PROJECTS,
    DEFAULT_OPENCODE_DB,
    DEFAULT_PI_SESSIONS,
)

# jsonl: append-only, sent as new segments. files: whole file when changed.
# sqlite: whole snapshot when changed. sqlite_rows: one full copy, then changed rows.
KINDS = ("jsonl", "files", "sqlite", "sqlite_rows")


@dataclass(frozen=True)
class Source:
    name: str
    kind: str
    root: Path  # a directory, or the database file itself
    pattern: str = "**/*"

    def files(self) -> Iterator[tuple[str, Path]]:
        """Yield (path relative to root, path), never following links out of root."""
        if self.root.is_file():
            yield self.root.name, self.root
            return
        base = self.root.resolve()
        for path in sorted(self.root.glob(self.pattern)):
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                if not path.resolve().is_relative_to(base):
                    continue
            except OSError:
                pass  # still yielded: reading it fails and is counted
            yield path.relative_to(self.root).as_posix(), path

    def blind_spots(self) -> int:
        """Count directories the glob cannot see: unreadable ones and links."""
        if not self.root.is_dir():
            return 0
        failed: list[OSError] = []
        links = 0
        for directory, names, _ in os.walk(self.root, onerror=failed.append):
            links += sum(os.path.islink(os.path.join(directory, n)) for n in names)
        return len(failed) + links


def default_sources() -> list[Source]:
    return [
        Source("claude", "jsonl", DEFAULT_CLAUDE_PROJECTS, "**/*.jsonl"),
        Source("pi", "jsonl", DEFAULT_PI_SESSIONS, "**/*.jsonl"),
        Source("antigravity_brain", "files", DEFAULT_AGY_BRAIN),
        Source("opencode", "sqlite_rows", DEFAULT_OPENCODE_DB),
    ]


def load_sources(config: Path | None) -> list[Source]:
    """Defaults plus the entries of a JSON config; a same-named entry replaces a default."""
    sources = {s.name: s for s in default_sources()}
    if config is None:
        return list(sources.values())
    for item in json.loads(config.read_text(encoding="utf-8")):
        source = Source(
            name=str(item["name"]),
            kind=str(item["kind"]),
            root=Path(item["root"]).expanduser(),
            pattern=str(item.get("pattern", "**/*")),
        )
        if source.kind not in KINDS:
            raise ValueError(f"unknown source kind: {source.kind}")
        if not source.name.replace("_", "").isalnum():
            raise ValueError("source name must be letters, digits or underscores")
        sources[source.name] = source
    return list(sources.values())
