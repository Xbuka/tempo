"""Restore drill: verify, decrypt and check downloaded objects on a trusted machine."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from tempo_data.backup.objects import open_object


def _target(out: Path, manifest: dict[str, Any], entry: dict[str, Any]) -> Path:
    relative = PurePosixPath(entry["path"])
    batch, source = manifest["batch"], entry["source"]
    if relative.is_absolute() or ".." in relative.parts or not batch.isalnum():
        raise ValueError("unsafe path")
    if not source.replace("_", "").isalnum():
        raise ValueError("unsafe source")
    step = f"{int(entry['generation'])}-{int(entry['order'])}-{int(entry['offset'])}"
    return out / manifest["class"] / batch / source / step / relative


def _sqlite_ok(path: Path) -> bool:
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            return conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def _assemble(parts: list[Path], target: Path) -> tuple[int, str]:
    digest, size = hashlib.sha256(), 0
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "wb") as out:
        for part in parts:
            data = part.read_bytes()
            digest.update(data)
            size += len(data)
            out.write(data)
    return size, digest.hexdigest()


def restore(
    files: list[Path],
    out: Path,
    verify_key: Ed25519PublicKey,
    decrypt: Callable[[bytes], bytes],
) -> dict[str, Any]:
    """Write every verified entry under `out`, one folder per batch, and return counts.

    Parts are spilled to disk as they are read, so memory holds one object at a time.
    Entries are not merged across batches: the manifests written next to them give the
    order (`previous_batch`), generation and offset needed to replay a history.
    """
    os.umask(0o077)
    bad = 0
    batches: dict[tuple[str, str], dict[str, Any]] = {}
    out.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out) as spill:
        for path in files:
            try:
                manifest, payloads = open_object(path.read_bytes(), verify_key, decrypt)
                if not manifest["batch"].isalnum():
                    raise ValueError("unsafe batch")
            except Exception:  # quarantine: count it and go on (LAG-ADR-012 decision 2)
                bad += 1
                continue
            key = (manifest["class"], manifest["batch"])
            batch = batches.setdefault(key, {"manifest": manifest, "seen": set(), "entries": {}})
            batch["seen"].add(manifest["object"])
            manifest_parts = Path(spill) / "-".join(key)
            manifest_parts.mkdir(exist_ok=True)
            for entry in manifest["entries"]:
                name = entry["payload"].rsplit(".", 1)[0]
                if not name.isdigit():
                    bad += 1
                    continue
                slot = batch["entries"].setdefault(name, {"entry": entry, "parts": {}})
                part = manifest_parts / f"{name}.{int(entry['part'])}"
                part.write_bytes(payloads[entry["payload"]])
                slot["parts"][entry["part"]] = part
        written = mismatched = incomplete = gaps = 0
        for (kind, _), batch in batches.items():
            manifest = batch["manifest"]
            incomplete += batch["seen"] != set(range(manifest["objects"]))
            previous = manifest["previous_batch"]
            gaps += previous is not None and (kind, previous) not in batches
            for slot in batch["entries"].values():
                entry = slot["entry"]
                if set(slot["parts"]) != set(range(entry["parts"])):
                    continue  # counted through the incomplete batch
                try:
                    target = _target(out, manifest, entry)
                    parts = [slot["parts"][i] for i in range(entry["parts"])]
                    size, digest = _assemble(parts, target)
                except (OSError, ValueError):
                    mismatched += 1
                    continue
                if (size, digest) != (entry["length"], entry["sha256"]) or (
                    entry["kind"] == "sqlite_full" and not _sqlite_ok(target)
                ):
                    mismatched += 1
                    continue
                written += 1
            summary = {k: v for k, v in manifest.items() if k not in ("entries", "object")}
            folder = out / kind / manifest["batch"]
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "manifest.json").write_text(json.dumps(summary, sort_keys=True))
    return {
        "objects": len(files),
        "bad_objects": bad,
        "batches": len(batches),
        "incomplete_batches": incomplete,
        "chain_gaps": gaps,
        "newest": {
            kind: max(b["manifest"]["created_at"] for k, b in batches.items() if k[0] == kind)
            for kind, _ in batches
        },
        "entries": written,
        "mismatched": mismatched,
    }
