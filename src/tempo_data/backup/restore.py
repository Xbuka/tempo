"""Restore drill: verify, decrypt and check downloaded objects on a trusted machine."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections.abc import Callable
from pathlib import Path, PurePosixPath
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


def restore(
    files: list[Path],
    out: Path,
    verify_key: Ed25519PublicKey,
    decrypt: Callable[[bytes], bytes],
) -> dict[str, Any]:
    """Write every verified entry under `out`, one folder per batch, and return counts.

    Entries are not merged across batches: the manifests written next to them give the
    order (`previous_batch`), generation and offset needed to replay a history.
    """
    os.umask(0o077)
    bad = 0
    batches: dict[tuple[str, str], dict[str, Any]] = {}
    for path in files:
        try:
            manifest, payloads = open_object(path.read_bytes(), verify_key, decrypt)
        except Exception:  # quarantine: count it and go on (LAG-ADR-012 decision 2)
            bad += 1
            continue
        key = (manifest["class"], manifest["batch"])
        batch = batches.setdefault(key, {"manifest": manifest, "seen": set(), "parts": {}})
        batch["seen"].add(manifest["object"])
        for entry in manifest["entries"]:
            name = entry["payload"].rsplit(".", 1)[0]
            slot = batch["parts"].setdefault(name, {"entry": entry, "data": {}})
            slot["data"][entry["part"]] = payloads[entry["payload"]]
    written = mismatched = incomplete = 0
    for batch in batches.values():
        manifest = batch["manifest"]
        complete = batch["seen"] == set(range(manifest["objects"]))
        incomplete += not complete
        for slot in batch["parts"].values():
            entry = slot["entry"]
            if set(slot["data"]) != set(range(entry["parts"])):
                continue  # counted through the incomplete batch
            data = b"".join(slot["data"][i] for i in range(entry["parts"]))
            if len(data) != entry["length"] or hashlib.sha256(data).hexdigest() != entry["sha256"]:
                mismatched += 1
                continue
            target = _target(out, manifest, entry)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            if entry["kind"] == "sqlite_full" and not _sqlite_ok(target):
                mismatched += 1
                continue
            written += 1
        summary = {k: v for k, v in manifest.items() if k not in ("entries", "object")}
        folder = out / manifest["class"] / manifest["batch"]
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "manifest.json").write_text(json.dumps(summary, sort_keys=True))
    return {
        "objects": len(files),
        "bad_objects": bad,
        "batches": len(batches),
        "incomplete_batches": incomplete,
        "entries": written,
        "mismatched": mismatched,
    }
