"""CI side of the backup (LAG-ADR-011 phase 4): read the records bucket only.

Lists first, skips quarantined objects without downloading them, rejects oversize ones,
verifies each signature before decrypting and writes the records to a folder for
`tempo-medallion`. Output is counts and fixed words: nothing from a record is printed.
"""

from __future__ import annotations

import os
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from tempo_data.backup.objects import open_object

STALE_AFTER = timedelta(days=3)
# A records object holds at most 128 MB of plaintext; larger is not from the job.
MAX_OBJECT = 200_000_000
MAX_PER_DAY = 20  # the job's daily cap for the records class


def _when(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def quarantine_list(path: Path | None) -> set[str]:
    """Object names the owner accepted as bad, one per line; # starts a comment."""
    if path is None or not path.exists():
        return set()
    lines = path.read_text(encoding="utf-8").splitlines()
    return {line.split("#")[0].strip() for line in lines} - {""}


def pull(
    listing: list[dict[str, Any]],
    fetch: Callable[[str, int], bytes],
    verify_key: Ed25519PublicKey,
    decrypt: Callable[[bytes], bytes],
    out_dir: Path,
    quarantined: set[str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Write the records of every good object to `out_dir` and return counts and problems."""
    now = now or datetime.now(UTC)
    wanted = [o for o in listing if o["name"] not in (quarantined or set())]
    days = Counter(o["timeCreated"][:10] for o in wanted)
    if any(count > MAX_PER_DAY for count in days.values()):
        # More than the Mac can send: someone else holds the upload key (LAG-ADR-012 3).
        return {"objects": len(wanted), "problems": ["flood"]}
    os.umask(0o077)
    out_dir.mkdir(parents=True, exist_ok=True)
    bad: list[str] = []
    batches: dict[str, dict[str, Any]] = {}
    records: set[str] = set()
    for item in wanted:
        name, size = item["name"], int(item["size"])
        try:
            if size > MAX_OBJECT:
                raise ValueError("oversize")
            manifest, payloads = open_object(fetch(name, size), verify_key, decrypt)
            if manifest["class"] != "run_record":
                raise ValueError("wrong class")
            batch = batches.setdefault(manifest["batch"], {"manifest": manifest, "seen": set()})
            batch["seen"].add(manifest["object"])
            for entry in manifest["entries"]:
                if entry["parts"] != 1 or not entry["path"].isalnum():
                    raise ValueError("unexpected entry")
                (out_dir / f"{entry['path']}.json").write_bytes(payloads[entry["payload"]])
                records.add(entry["path"])
        except Exception:  # quarantine: the object name is opaque and safe to report
            bad.append(name)
    problems = ["bad_object"] if bad else []
    manifests = [b["manifest"] for b in batches.values()]
    if any(b["seen"] != set(range(b["manifest"]["objects"])) for b in batches.values()):
        problems.append("incomplete_batch")
    if any(m["previous_batch"] and m["previous_batch"] not in batches for m in manifests):
        problems.append("chain_gap")
    newest = max(manifests, key=lambda m: m["created_at"], default=None)
    if newest is None or now - _when(newest["created_at"]) > STALE_AFTER:
        problems.append("stale_records")
    raw = newest["last_raw_confirmed"] if newest else None
    if raw is None or now - _when(raw["at"]) > STALE_AFTER:
        problems.append("stale_raw")
    return {
        "objects": len(wanted),
        "bad_objects": bad,
        "batches": len(batches),
        "records": len(records),
        "rejected_on_mac": newest["rejected"] if newest else 0,
        "problems": problems,
    }
