"""Which agent stores the backup reads. Every source is opened read-only."""

from __future__ import annotations

import errno
import json
import os
import stat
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
    follow: tuple[Path, ...] = ()  # other folders a linked file may live in

    def _linked_file(self, path: Path) -> str:
        """Say what a link under the root is: "take", "broken", "directory" or "outside"."""
        try:
            target = path.resolve(strict=True)
            info = target.stat()
        except (FileNotFoundError, NotADirectoryError, RuntimeError):  # RuntimeError: a loop
            return "broken"
        except OSError as exc:
            # A loop is gone for good; anything else (no permission) hides a real file.
            return "broken" if exc.errno == errno.ELOOP else "outside"
        if not stat.S_ISREG(info.st_mode):
            return "directory"  # counted by blind_spots
        roots = [self.root.resolve(), *(r.resolve() for r in self.follow)]
        # Only the owner's own files: /tmp is writable by anyone.
        if info.st_uid != os.getuid() or not any(target.is_relative_to(r) for r in roots):
            return "outside"
        return "take"

    def links(self) -> tuple[int, int]:
        """Count linked files left out: (not allowed to follow, broken)."""
        if not self.root.is_dir():
            return 0, 0
        kinds = [self._linked_file(p) for p in self.root.glob(self.pattern) if p.is_symlink()]
        return kinds.count("outside"), kinds.count("broken")

    def files(self) -> Iterator[tuple[str, Path]]:
        """Yield (path relative to root, path), following only links to allowed files."""
        if self.root.is_file():
            yield self.root.name, self.root
            return
        base = self.root.resolve()
        for path in sorted(self.root.glob(self.pattern)):
            try:
                if path.is_symlink():
                    if self._linked_file(path) != "take":
                        continue
                elif not path.is_file() or not path.resolve().is_relative_to(base):
                    continue
            except OSError:
                pass  # still yielded: reading it fails and is counted
            yield path.relative_to(self.root).as_posix(), path

    def blind_spots(self) -> int:
        """Count directories the glob cannot see: unreadable ones and links out of root."""
        if not self.root.is_dir():
            return 0
        base = self.root.resolve()
        failed: list[OSError] = []
        links = 0
        for directory, names, _ in os.walk(self.root, onerror=failed.append):
            for name in names:
                path = Path(directory) / name
                # A link back into the root hides nothing: its content is walked anyway.
                if path.is_symlink() and not path.resolve().is_relative_to(base):
                    links += 1
        return len(failed) + links


TEMPORARY = (Path("/private/tmp"), Path("/tmp"))


def default_sources() -> list[Source]:
    return [
        Source("claude", "jsonl", DEFAULT_CLAUDE_PROJECTS, "**/*.jsonl"),
        # Some Pi session files are links into the temporary folder, which macOS empties.
        Source("pi", "jsonl", DEFAULT_PI_SESSIONS, "**/*.jsonl", TEMPORARY),
        Source("antigravity_brain", "files", DEFAULT_AGY_BRAIN),
        Source("opencode", "sqlite_rows", DEFAULT_OPENCODE_DB),
    ]


def load_sources(config: Path | None) -> list[Source]:
    """Defaults plus the entries of a JSON config; a same-named entry replaces a default."""
    sources = {s.name: s for s in default_sources()}
    if config is None:
        return list(sources.values())
    for item in json.loads(config.read_text(encoding="utf-8")):
        name, root = str(item["name"]), Path(item["root"]).expanduser()
        default = sources.get(name)
        kept = default.follow if default and default.root == root else ()
        if "follow" in item and not (
            isinstance(item["follow"], list)
            and all(isinstance(p, str) and p.startswith(("/", "~/")) for p in item["follow"])
        ):
            raise ValueError("follow must be a list of absolute folders")
        source = Source(
            name=name,
            kind=str(item["kind"]),
            root=root,
            pattern=str(item.get("pattern", "**/*")),
            follow=tuple(Path(p).expanduser() for p in item["follow"])
            if "follow" in item
            else kept,
        )
        if source.kind not in KINDS:
            raise ValueError(f"unknown source kind: {source.kind}")
        if not source.name.replace("_", "").isalnum():
            raise ValueError("source name must be letters, digits or underscores")
        sources[source.name] = source
    return list(sources.values())
