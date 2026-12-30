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
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tempo_data.backup import sqlite_export
from tempo_data.backup.records import RecordGate, Rejected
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
        state: dict[str, Any] = {"files": {}, "raw_records": [], "records": []}
        return state | {"last_raw_confirmed": None, "last_batch": {}}
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value: Any) -> None:
    """Write to a temporary file and rename, so a crash cannot leave half a manifest."""
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", opener=lambda p, f: os.open(p, f, 0o600)) as fh:
        json.dump(value, fh, indent=2, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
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
            fh.flush()
            os.fsync(fh.fileno())  # a staged batch may wait days before it is sent
        self.entries.append(Entry(length=len(data), sha256=_digest(data), payload=name, **fields))


class _Splitter:
    def __init__(self, state: dict[str, Any], out: Path) -> None:
        self.state = state
        self.sets = {name: _Set(out / name) for name in CLASSES}
        self.files: dict[str, Any] = {}  # state updates, applied only on confirm
        self.records: dict[str, list[str]] = {name: [] for name in CLASSES}
        self.errors: dict[str, int] = {}
        self.broken_links = 0

    def _error(self, exc: BaseException | str, count: int = 1) -> None:
        name = exc if isinstance(exc, str) else type(exc).__name__
        self.errors[name] = self.errors.get(name, 0) + count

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
        end = data.rfind(b"\n") + 1
        try:
            json.loads(data[end:])  # a complete last line without newline is data
        except (ValueError, RecursionError):
            data = data[:end]  # a half-written last line waits
        offset = generation = order = 0
        if old and "prefix_sha256" not in old:  # the source changed kind
            generation = old["generation"] + 1
        elif old:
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
            full = old is None or old.get("schema") != schema or "rows" not in old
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
        try:  # a root that cannot be read must not stop the other sources
            if not source.root.exists():
                return False
            if unseen := source.blind_spots():
                self._error("unreadable_or_linked_directory", unseen)
            outside, broken = source.links()
            if outside:
                self._error("linked_file_not_followed", outside)
            self.broken_links += broken  # nothing left to back up, so not an error
            files = list(source.files())
        except OSError as exc:
            self._error(exc)
            return True
        for rel, path in files:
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
                self._error(exc)
        return True

    def run_records(self, directories: list[Path], gate: RecordGate) -> dict[str, int]:
        rejected: dict[str, int] = {}
        for directory in directories:
            try:  # listdir, unlike glob, reports a directory it cannot read
                names = sorted(n for n in os.listdir(directory) if n.endswith(".json"))
            except OSError as exc:
                self._error(exc)
                continue
            for path in (directory / n for n in names):
                try:
                    if not path.is_symlink() and path.is_file():
                        self.record(path, gate, rejected)
                except Exception as exc:  # one bad record must not stop the backup
                    self._error(exc)
        return rejected

    def record(self, path: Path, gate: RecordGate, rejected: dict[str, int]) -> None:
        """The whole record goes to raw; only the gated copy goes to the records class."""
        data = path.read_bytes()
        digest = _digest(data)
        fields = {"generation": 0, "offset": 0, "order": 0}
        new_raw = digest not in self.state["raw_records"] + self.records["raw"]
        new_clean = digest not in self.state["records"] + self.records["run_record"]
        if new_raw:
            # Names repeat across worktrees, so the content hash keeps them apart.
            name = f"{digest}/{path.name}"
            self.sets["raw"].add(data, source="record", path=name, kind="file", **fields)
            self.records["raw"].append(digest)
        if not new_clean:
            return
        try:
            clean = gate.clean(data)
        except Rejected as exc:
            if new_raw:
                rejected[str(exc)] = rejected.get(str(exc), 0) + 1
            return
        # The file name is free text, so CI sees only the hash of its own copy.
        self.sets["run_record"].add(
            clean, source="run_record", path=_digest(clean), kind="record", **fields
        )
        self.records["run_record"].append(digest)


def split(
    sources: list[Source],
    record_dirs: list[Path],
    state_path: Path,
    out_dir: Path,
    schemas_dir: Path = DEFAULT_SCHEMAS_DIR,
    configured: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Stage what is new since the confirmed state and return counts only."""
    if out_dir.exists() and any(out_dir.iterdir()):
        raise ValueError("staging directory is not empty")
    resolved = out_dir.resolve()
    state_file = state_path.resolve()
    for root in [s.root for s in sources] + record_dirs:
        if state_file.is_relative_to(root.resolve()):
            raise ValueError("state file overlaps a source")
        if resolved.is_relative_to(root.resolve()) or root.resolve().is_relative_to(resolved):
            raise ValueError("staging directory overlaps a source")
    out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    state = load_state(state_path)
    splitter = _Splitter(state, out_dir)
    missing = [s.name for s in sources if not splitter.source(s)]
    gate = RecordGate(schemas_dir / "run_record.schema.json")
    missing += ["run_records" for d in record_dirs if not d.is_dir()]
    rejected = splitter.run_records([d for d in record_dirs if d.is_dir()], gate)
    # A batch names the last confirmed one, so a restore can follow that chain and skip
    # batches whose upload was never confirmed.
    batch = uuid.uuid4().hex
    # A store that was configured, or backed up before, and is gone is worth an alert.
    # A default source that was never there is not.
    # Without `configured` the caller did not say, so every absent source counts.
    known = {key.split(":", 1)[0] for key in state["files"]} | {"run_records"}
    lost = sum(configured is None or name in known | configured for name in missing)
    created = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    for name, group in splitter.sets.items():
        manifest: dict[str, Any] = {"schema_version": "backup_manifest/1", "class": name}
        manifest |= {"batch": batch, "created_at": created}
        manifest["previous_batch"] = state["last_batch"].get(name)
        manifest["entries"] = [asdict(e) for e in group.entries]
        if name == "run_record":  # written even when empty, so CI can see a stale bucket
            manifest["last_raw_confirmed"] = state["last_raw_confirmed"]
            manifest["rejected"] = sum(rejected.values())
            manifest["errors"] = splitter.errors
            manifest["missing_sources"] = lost  # names are free text
        write_json(group.directory / MANIFEST, manifest)
    pending = {"batch": batch, "files": splitter.files}
    pending |= {"previous_batch": {name: state["last_batch"].get(name) for name in CLASSES}}
    pending |= {"raw_records": splitter.records["raw"], "records": splitter.records["run_record"]}
    write_json(out_dir / "pending.json", pending)
    return {
        "raw": len(splitter.sets["raw"].entries),
        "raw_bytes": sum(e.length for e in splitter.sets["raw"].entries),
        "run_record": len(splitter.sets["run_record"].entries),
        "rejected": rejected,
        "missing_sources": missing,
        "missing_known": lost,
        "errors": splitter.errors,
        "broken_links": splitter.broken_links,
    }


def confirm(
    state_path: Path,
    out_dir: Path,
    classes: tuple[str, ...] = CLASSES,
    last_raw: dict[str, Any] | None = None,
) -> None:
    """Fold the classes the provider fully confirmed into the state, one class at a time."""
    pending = json.loads((out_dir / "pending.json").read_text(encoding="utf-8"))
    state = load_state(state_path)
    for name in classes:
        if state["last_batch"].get(name) != pending["previous_batch"][name]:
            raise ValueError("another batch was confirmed since this split; split again")
    if "raw" in classes:
        state["files"].update(pending["files"])
        state["raw_records"] = sorted(set(state["raw_records"]) | set(pending["raw_records"]))
    if "run_record" in classes:
        state["records"] = sorted(set(state["records"]) | set(pending["records"]))
    state["last_batch"] |= {name: pending["batch"] for name in classes}
    if last_raw is not None:
        # CI reads this value, so only a time and a size are kept.
        at = datetime.fromisoformat(str(last_raw["at"]).replace("Z", "+00:00"))
        stamp = at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        state["last_raw_confirmed"] = {"at": stamp, "bytes": int(last_raw["bytes"])}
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
    except Exception as exc:  # the class only: a message or traceback can hold a path
        print(f"HG-BACKUP-SPLIT: {type(exc).__name__}", file=sys.stderr)
        return 2
    print(json.dumps(summary, sort_keys=True))
    return 1 if summary["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
