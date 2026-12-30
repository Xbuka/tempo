"""Split new agent data into a raw/ and a run_record/ upload set (LAG-ADR-011 phase 2).

Nothing here touches the network. The state file describes what a provider has confirmed;
a split only reads it. Phase 3 calls `confirm` after a confirmed upload, so an upload that
never happened is planned again on the next run.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from tempo_data.backup import sqlite_export
from tempo_data.backup.records import RecordGate
from tempo_data.backup.sources import Source, load_sources
from tempo_data.medallion import DEFAULT_SCHEMAS_DIR

CLASSES = ("raw", "run_record")
MANIFEST = "manifest.json"


@dataclass
class Entry:
    source: str
    path: str  # relative to the source root; travels only inside the encrypted archive
    kind: str
    generation: int
    offset: int
    length: int
    order: int
    sha256: str
    payload: str


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_state(path: Path) -> dict[str, Any]:
    """Read confirmed state; a missing file means nothing was uploaded yet."""
    if not path.exists():
        return {"files": {}, "records": [], "last_raw_confirmed": None}
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value: Any) -> None:
    """Write to a temporary file and rename, so a crash cannot leave half a manifest."""
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", opener=lambda p, f: os.open(p, f, 0o600)) as fh:
        json.dump(value, fh, indent=2, sort_keys=True)
    os.replace(tmp, path)


class _Set:
    """One class's staging directory and its manifest entries."""

    def __init__(self, directory: Path) -> None:
        directory.mkdir(mode=0o700)
        self.directory = directory
        self.entries: list[Entry] = []

    def add(self, data: bytes, **fields: Any) -> None:
        name = f"{len(self.entries):08d}"
        target = self.directory / name
        with open(target, "xb", opener=lambda p, f: os.open(p, f, 0o600)) as fh:
            fh.write(data)
        self.entries.append(Entry(length=len(data), sha256=_digest(data), payload=name, **fields))


class _Splitter:
    def __init__(self, state: dict[str, Any], out: Path) -> None:
        self.state = state
        self.sets = {name: _Set(out / name) for name in CLASSES}
        self.files: dict[str, Any] = {}  # state updates, applied only on confirm
        self.records: list[str] = []
        self.errors: dict[str, int] = {}

    def _emit(
        self, source: Source, rel: str, data: bytes, offset: int, new: dict[str, Any]
    ) -> None:
        self.sets["raw"].add(
            data,
            source=source.name,
            path=rel,
            kind=new["kind"],
            generation=new["generation"],
            offset=offset,
            order=new["order"],
        )
        self.files[f"{source.name}:{rel}"] = new

    def jsonl(self, source: Source, rel: str, path: Path) -> None:
        old = self.state["files"].get(f"{source.name}:{rel}")
        data = path.read_bytes()
        data = data[: data.rfind(b"\n") + 1]  # a half-written last line waits
        offset = generation = order = 0
        if old:
            generation, offset, order = old["generation"], old["offset"], old["order"] + 1
            if len(data) < offset or _digest(data[:offset]) != old["prefix_sha256"]:
                generation, offset, order = generation + 1, 0, 0  # rotated or truncated
        if len(data) == offset:
            return
        new = {"kind": "jsonl", "generation": generation, "order": order}
        new |= {"offset": len(data), "prefix_sha256": _digest(data)}
        self._emit(source, rel, data[offset:], offset, new)

    def whole_file(self, source: Source, rel: str, data: bytes, kind: str) -> None:
        old = self.state["files"].get(f"{source.name}:{rel}")
        digest = _digest(data)
        if old and old.get("sha256") == digest:
            return
        generation = old["generation"] + 1 if old else 0
        new = {"kind": kind, "generation": generation, "order": 0, "sha256": digest}
        self._emit(source, rel, data, 0, new)

    def sqlite_rows(self, source: Source, rel: str, path: Path) -> None:
        old = self.state["files"].get(f"{source.name}:{rel}")
        with sqlite_export.snapshot(path) as copy:
            schema = sqlite_export.schema_hash(copy)
            full = old is None or old.get("schema") != schema
            seen: dict[str, str] = {}
            changed: list[str] = []
            for table, key, line in sqlite_export.rows(copy):
                row_key = f"{table}\x00{key}"
                seen[row_key] = _digest(line.encode("utf-8"))
                if not full and old["rows"].get(row_key) != seen[row_key]:
                    changed.append(line)
            if full:
                generation, order = (old["generation"] + 1 if old else 0), 0
                kind = "sqlite_full"
                data = copy.read_bytes()
            else:
                if not changed:
                    return
                generation, order = old["generation"], old["order"] + 1
                kind = "sqlite_rows"
                data = ("\n".join(changed) + "\n").encode("utf-8")
        new = {"kind": kind, "generation": generation, "order": order}
        # Deleted rows keep their hash: the backup is append-only and never removes data.
        new |= {"schema": schema, "rows": seen if full else old["rows"] | seen}
        self._emit(source, rel, data, 0, new)

    def source(self, source: Source) -> bool:
        """Split one source; return False when it is absent on this machine."""
        if not source.root.exists():
            return False
        for rel, path in source.files():
            try:
                if source.kind == "jsonl":
                    self.jsonl(source, rel, path)
                elif source.kind == "sqlite_rows":
                    self.sqlite_rows(source, rel, path)
                elif source.kind == "sqlite":
                    with sqlite_export.snapshot(path) as copy:
                        self.whole_file(source, rel, copy.read_bytes(), "sqlite_full")
                else:
                    self.whole_file(source, rel, path.read_bytes(), "file")
            except Exception as exc:  # one bad file must not stop the backup
                name = type(exc).__name__
                self.errors[name] = self.errors.get(name, 0) + 1
        return True

    def run_records(self, directories: list[Path], gate: RecordGate) -> dict[str, int]:
        sent = set(self.state["records"])
        rejected: dict[str, int] = {}
        for directory in directories:
            for path in sorted(directory.glob("*.json")):
                if path.is_symlink() or not path.is_file():
                    continue
                data = path.read_bytes()
                digest = _digest(data)
                if digest in sent:
                    continue
                sent.add(digest)
                self.records.append(digest)
                reason = gate.reject_reason(data)
                fields = {"generation": 0, "offset": 0, "order": 0}
                if reason is None:
                    # The file name is free text, so CI sees only the content hash.
                    self.sets["run_record"].add(
                        data, source="run_record", path=digest, kind="record", **fields
                    )
                else:
                    rejected[reason] = rejected.get(reason, 0) + 1
                    self.sets["raw"].add(
                        data, source="rejected_record", path=path.name, kind="file", **fields
                    )
        return rejected


def split(
    sources: list[Source],
    record_dirs: list[Path],
    state_path: Path,
    out_dir: Path,
    schemas_dir: Path = DEFAULT_SCHEMAS_DIR,
) -> dict[str, Any]:
    """Stage what is new since the confirmed state and return counts only."""
    if out_dir.exists() and any(out_dir.iterdir()):
        raise ValueError("staging directory is not empty")
    resolved = out_dir.resolve()
    for root in [s.root for s in sources] + record_dirs:
        if resolved.is_relative_to(root.resolve()) or root.resolve().is_relative_to(resolved):
            raise ValueError("staging directory overlaps a source")
    out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    state = load_state(state_path)
    splitter = _Splitter(state, out_dir)
    missing = [s.name for s in sources if not splitter.source(s)]
    gate = RecordGate(schemas_dir / "run_record.schema.json")
    rejected = splitter.run_records([d for d in record_dirs if d.is_dir()], gate)
    for name, group in splitter.sets.items():
        manifest: dict[str, Any] = {"schema_version": "backup_manifest/1", "class": name}
        manifest["entries"] = [asdict(e) for e in group.entries]
        if name == "run_record":  # written even when empty, so CI can see a stale bucket
            manifest["last_raw_confirmed"] = state["last_raw_confirmed"]
            manifest["rejected"] = sum(rejected.values())
        write_json(group.directory / MANIFEST, manifest)
    write_json(out_dir / "pending.json", {"files": splitter.files, "records": splitter.records})
    return {
        "raw": len(splitter.sets["raw"].entries),
        "raw_bytes": sum(e.length for e in splitter.sets["raw"].entries),
        "run_record": len(splitter.sets["run_record"].entries),
        "rejected": rejected,
        "missing_sources": missing,
        "errors": splitter.errors,
    }


def confirm(state_path: Path, out_dir: Path, last_raw: dict[str, Any] | None = None) -> None:
    """Fold a staged split into the confirmed state, after the provider confirmed it all."""
    pending = json.loads((out_dir / "pending.json").read_text(encoding="utf-8"))
    state = load_state(state_path)
    state["files"].update(pending["files"])
    state["records"] = sorted(set(state["records"]) | set(pending["records"]))
    if last_raw is not None:
        state["last_raw_confirmed"] = last_raw
    state_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_json(state_path, state)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tempo-backup-split", description=__doc__)
    parser.add_argument("--state", type=Path, required=True, help="confirmed state (read only)")
    parser.add_argument("--out-dir", type=Path, required=True, help="empty staging directory")
    parser.add_argument("--sources", type=Path, help="JSON list that adds or replaces sources")
    parser.add_argument("--run-records-dir", type=Path, action="append", default=[])
    args = parser.parse_args(argv)
    records = list(args.run_records_dir)
    if not records and os.environ.get("TEMPO_RUN_RECORDS_DIR"):
        records = [Path(os.environ["TEMPO_RUN_RECORDS_DIR"])]
    try:
        summary = split(load_sources(args.sources), records, args.state, args.out_dir)
    except (OSError, ValueError, KeyError) as exc:
        print(f"HG-BACKUP-SPLIT: {type(exc).__name__}", file=sys.stderr)
        return 2
    print(json.dumps(summary, sort_keys=True))
    return 1 if summary["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
