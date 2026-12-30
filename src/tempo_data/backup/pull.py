"""CI side of the backup (LAG-ADR-011 phase 4): read the records bucket only.

Lists first, skips quarantined objects without downloading them, rejects oversize ones,
verifies each signature before decrypting and writes the records to a folder for
`tempo-medallion`. Output is counts and fixed words: nothing from a record is printed.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from tempo_data.backup.objects import open_object

STALE_AFTER = timedelta(days=3)
# A records object holds at most 128 MB of plaintext; larger is not from the job.
MAX_OBJECT = 200_000_000
MAX_PER_DAY = 20  # the job's daily cap for the records class
CLOCK_SKEW = timedelta(days=1)
_ID = re.compile(r"[0-9a-f]{32}")


def _when(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def quarantine_list(path: Path | None) -> set[str]:
    """What the owner accepted: object names or their hash, and missing or incomplete batch ids.

    One per line; a line starting with # or text after " #" is a comment.
    """
    if path is None or not path.exists():
        return set()
    lines = path.read_text(encoding="utf-8").splitlines()
    return {re.split(r"(?:^|\s)#", line)[0].strip() for line in lines} - {""}


def safe_name(name: str) -> str:
    """Logs are public and an uploader picks names, so only the job's own shape is printed."""
    return name if _ID.fullmatch(name) else "sha256:" + hashlib.sha256(name.encode()).hexdigest()


def _checked(manifest: dict[str, Any], payloads: dict[str, bytes], now: datetime) -> list:
    """Validate a whole object before anything of it is kept."""
    if manifest["class"] != "run_record":
        raise ValueError("wrong class")
    if _when(manifest["created_at"]) > now + CLOCK_SKEW:
        raise ValueError("from the future")
    raw = manifest["last_raw_confirmed"]
    if raw and _when(raw["at"]) > now + CLOCK_SKEW:  # naive timestamps raise here too
        raise ValueError("from the future")
    previous = manifest["previous_batch"]
    if not all(_ID.fullmatch(i) for i in (manifest["batch"], previous or manifest["batch"])):
        raise ValueError("unexpected batch id")
    for key in ("object", "objects", "rejected", "missing_sources"):
        if type(manifest[key]) is not int:
            raise ValueError("unexpected count")
    dict(manifest["errors"])
    records = []
    for entry in manifest["entries"]:
        if entry["parts"] != 1 or not re.fullmatch("[0-9a-f]+", entry["path"]):
            raise ValueError("unexpected entry")
        records.append((entry["path"], payloads[entry["payload"]]))
    return records


def pull(
    listing: list[dict[str, Any]],
    fetch: Callable[[str, int], bytes],
    verify_key: Ed25519PublicKey,
    decrypt: Callable[[bytes], bytes],
    out_dir: Path,
    quarantined: set[str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Write the records of every good object to `out_dir` and return counts and problems.

    A failed download raises: it says nothing about the object, so nothing is judged.
    """
    now = now or datetime.now(UTC)
    accepted = quarantined or set()
    wanted = [o for o in listing if not {o["name"], safe_name(o["name"])} & accepted]
    days = Counter(o["timeCreated"][:10] for o in wanted)
    if any(count > MAX_PER_DAY for count in days.values()):
        # More than the Mac can send: someone else holds the upload key (LAG-ADR-012 3).
        return {"objects": len(wanted), "problems": ["flood"]}
    os.umask(0o077)
    out_dir.mkdir(parents=True, exist_ok=True)
    bad: dict[str, str] = {}
    batches: dict[str, dict[str, Any]] = {}
    records: set[str] = set()
    for item in wanted:
        name, size = item["name"], int(item["size"])
        if size > MAX_OBJECT:
            bad[safe_name(name)] = "oversize"
            continue
        data = fetch(name, size)
        try:
            manifest, payloads = open_object(data, verify_key, decrypt)
            checked = _checked(manifest, payloads, now)
        except InvalidSignature:
            bad[safe_name(name)] = "signature"
        except FileNotFoundError:  # no `age` here: that judges no object
            raise
        except subprocess.CalledProcessError:
            bad[safe_name(name)] = "decrypt"
        except Exception:  # quarantine: only the safe name and the stage are reported
            bad[safe_name(name)] = "content"
        else:
            batch = batches.setdefault(manifest["batch"], {"manifest": manifest, "seen": set()})
            batch["seen"].add(manifest["object"])
            for path, body in checked:
                (out_dir / f"{path}.json").write_bytes(body)
                records.add(path)
    problems = ["bad_object"] if bad else []
    manifests = [b["manifest"] for b in batches.values()]
    incomplete = sorted(
        i
        for i, b in batches.items()
        if i not in accepted and b["seen"] != set(range(b["manifest"]["objects"]))
    )
    if incomplete:
        problems.append("incomplete_batch")
    previous = {m["previous_batch"] for m in manifests} - {None}
    missing = sorted(previous - batches.keys() - accepted)
    if missing:
        problems.append("chain_gap")
    newest = max(manifests, key=lambda m: _when(m["created_at"]), default=None)
    if newest is None or now - _when(newest["created_at"]) > STALE_AFTER:
        problems.append("stale_records")
    raw = newest["last_raw_confirmed"] if newest else None
    if raw is None or now - _when(raw["at"]) > STALE_AFTER:
        problems.append("stale_raw")
    # The newest batch says how the last run on the Mac went.
    if newest and newest["missing_sources"]:
        problems.append("mac_missing_source")
    if newest and newest["errors"]:
        problems.append("mac_errors")
    return {
        "objects": len(wanted),
        "bad_objects": bad,
        "missing_batches": missing,
        "incomplete_batches": incomplete,
        "batches": len(batches),
        "records": len(records),
        "rejected_on_mac": sum(m["rejected"] for m in manifests),
        "problems": problems,
    }
