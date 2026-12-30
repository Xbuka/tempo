"""The daily backup job: split, encrypt, sign, upload, confirm (LAG-ADR-011 phase 3).

A staged split stays on disk until the provider confirmed all of it, so a run stopped by a
daily cap or an error resumes where it left off. Messages carry counts and fixed words only.
"""

from __future__ import annotations

import base64
import fcntl
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import serialization

from tempo_data.backup import objects
from tempo_data.backup.sources import load_sources
from tempo_data.backup.split import CLASSES, MANIFEST, confirm, load_state, split, write_json

STALE_AFTER = timedelta(days=3)
DEFAULT_CAPS = {
    "raw": {"objects": 100, "bytes": 2_000_000_000},
    "run_record": {"objects": 20, "bytes": 200_000_000},
}


@dataclass
class Config:
    work_dir: Path
    region: str
    namespace: str
    tenancy: str
    user: str
    fingerprint: str
    buckets: dict[str, str]
    recipients: dict[str, list[str]]
    keychain: dict[str, str]
    run_records_dirs: list[Path] = field(default_factory=list)
    sources: Path | None = None
    object_bytes: int = 256_000_000
    caps: dict[str, dict[str, int]] = field(default_factory=lambda: dict(DEFAULT_CAPS))

    def __post_init__(self) -> None:
        raw, records = self.recipients["raw"], self.recipients["run_record"]
        # The raw class must never be readable by the CI key (LAG-ADR-011 §2).
        if len(raw) != 1 or len(set(records)) != 2 or raw[0] not in records:
            raise ValueError("raw needs the raw key only; records need the raw and CI keys")
        for name in CLASSES:
            if self.caps[name]["bytes"] < self.object_bytes + self.object_bytes // 50:
                raise ValueError("daily byte cap is below one object")


def load_config(path: Path) -> Config:
    values: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    values["work_dir"] = Path(values["work_dir"]).expanduser()
    values["run_records_dirs"] = [Path(d).expanduser() for d in values.get("run_records_dirs", [])]
    if values.get("sources"):
        values["sources"] = Path(values["sources"]).expanduser()
    values["caps"] = DEFAULT_CAPS | values.get("caps", {})
    return Config(**values)


def keychain_secret(service: str) -> bytes:
    """Read a base64 secret from the macOS Keychain."""
    command = ["security", "find-generic-password", "-s", service, "-w"]
    out = subprocess.run(command, capture_output=True, check=True).stdout
    return base64.b64decode(out.strip())


def notify(message: str) -> None:
    """Local alert. `message` must be a fixed text."""
    print(f"tempo-backup: {message}", file=sys.stderr)
    if sys.platform == "darwin":
        script = f'display notification "{message}" with title "tempo-backup"'
        subprocess.run(["osascript", "-e", script], check=False, capture_output=True)


@dataclass
class Job:
    config: Config
    put: Callable[[str, str, bytes], None]
    signing_key: Any
    encrypt: objects.Encrypt = objects.age_encrypt
    alert: Callable[[str], None] = notify
    now: Callable[[], datetime] = lambda: datetime.now(UTC)

    def __post_init__(self) -> None:
        self.work = self.config.work_dir
        self.state = self.work / "state.json"
        self.summary: dict[str, Any] = {"uploaded": {n: 0 for n in CLASSES}, "capped": []}
        self.summary["errors"] = {}

    def _spend(self, name: str, size: int) -> bool:
        """Count the attempt before sending, so a resend loop still hits the cap."""
        path = self.work / "usage.json"
        today = self.now().strftime("%Y-%m-%d")
        usage = json.loads(path.read_text()) if path.exists() else {}
        if usage.get("date") != today:
            usage = {"date": today}
        count, total = usage.get(name, [0, 0])
        cap = self.config.caps[name]
        if count + 1 > cap["objects"] or total + size > cap["bytes"]:
            return False
        usage[name] = [count + 1, total + size]
        write_json(path, usage)
        return True

    def _split(self, out: Path, sources: list[Any]) -> None:
        shutil.rmtree(out, ignore_errors=True)
        result = split(sources, self.config.run_records_dirs, self.state, out)
        for kind, count in result["errors"].items():
            self.summary["errors"][kind] = self.summary["errors"].get(kind, 0) + count

    def _send(self, staging: Path, name: str) -> None:
        """Upload one class of a staged split and confirm it once all objects are up."""
        progress_path = staging / f"progress-{name}.json"
        objects_dir = staging / f"objects-{name}"
        if progress_path.exists():
            progress = json.loads(progress_path.read_text())
        else:
            shutil.rmtree(objects_dir, ignore_errors=True)
            objects_dir.mkdir(mode=0o700)
            manifest = json.loads((staging / name / MANIFEST).read_text())
            if name == "run_record":  # raw goes first, so report what is confirmed now
                manifest["last_raw_confirmed"] = load_state(self.state)["last_raw_confirmed"]
            names = objects.build(
                staging / name,
                manifest,
                objects_dir,
                self.config.object_bytes,
                self.config.recipients[name],
                self.signing_key,
                self.encrypt,
            )
            progress = {"objects": names, "sent": [], "bytes": 0, "confirmed": False}
            write_json(progress_path, progress)
        if progress["confirmed"]:
            return
        for file in progress["objects"]:
            if file in progress["sent"]:
                continue
            body = (objects_dir / file).read_bytes()
            if not self._spend(name, len(body)):
                self.summary["capped"].append(name)
                return
            # A new name on each attempt: an earlier lost reply cannot block the retry.
            self.put(self.config.buckets[name], objects.object_name(), body)
            progress["sent"].append(file)
            progress["bytes"] += len(body)
            write_json(progress_path, progress)
            self.summary["uploaded"][name] += 1
        last_raw = None
        if name == "raw":
            last_raw = {"at": self.now().isoformat(), "bytes": progress["bytes"]}
        confirm(self.state, staging, classes=(name,), last_raw=last_raw)
        progress["confirmed"] = True
        write_json(progress_path, progress)

    def _done(self, staging: Path, name: str) -> bool:
        path = staging / f"progress-{name}.json"
        return path.exists() and json.loads(path.read_text())["confirmed"]

    def run(self) -> dict[str, Any]:
        staging = self.work / "staging"
        leftover = (staging / "pending.json").exists()
        if not leftover:
            self._split(staging, load_sources(self.config.sources))
        records_done_before = leftover and self._done(staging, "run_record")
        failure: Exception | None = None
        for name in CLASSES:  # a failing class does not block the other
            try:
                self._send(staging, name)
            except Exception as exc:
                failure = exc
        if records_done_before:
            # These records went out on an earlier day, and CI expects a batch every day.
            daily = self.work / "staging-records"
            try:
                self._split(daily, [])
                self._send(daily, "run_record")
            finally:
                shutil.rmtree(daily, ignore_errors=True)
        if all(self._done(staging, name) for name in CLASSES):
            shutil.rmtree(staging)
        if failure is not None:
            raise failure
        return self.summary

    def check_stale(self) -> None:
        last = load_state(self.state)["last_raw_confirmed"]
        marker = self.work / "first-run"
        if not marker.exists():
            marker.write_text(self.now().isoformat())
        since = last["at"] if last else marker.read_text()
        if self.now() - datetime.fromisoformat(since.replace("Z", "+00:00")) > STALE_AFTER:
            self.alert("no raw upload confirmed for 3 days")


def run(job: Job) -> int:
    """Run once under a lock and raise the local alerts. 0 complete, 1 partial, 2 failed."""
    job.work.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(job.work / "lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("tempo-backup: another run is active", file=sys.stderr)
            return 1
        try:
            summary = job.run()
        except Exception as exc:  # the class only: a message can hold a path or identifier
            job.alert(f"backup failed: {type(exc).__name__}")
            job.check_stale()
            return 2
        job.check_stale()
    if summary["capped"]:
        job.alert("daily upload cap reached")
    if summary["errors"]:
        job.alert("some sources could not be read")
    print(json.dumps(summary, sort_keys=True))
    return 1 if summary["capped"] or summary["errors"] else 0


def job_from_config(path: Path) -> Job:
    from tempo_data.backup.oci import Uploader

    os.umask(0o077)
    config = load_config(path)
    uploader = Uploader(
        config.region,
        config.namespace,
        f"{config.tenancy}/{config.user}/{config.fingerprint}",
        keychain_secret(config.keychain["api_key"]),
    )
    signing = serialization.load_pem_private_key(
        keychain_secret(config.keychain["signing_key"]), password=None
    )
    return Job(config, uploader.put, signing)
