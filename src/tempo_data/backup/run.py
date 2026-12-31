"""The daily backup job: split, encrypt, sign, upload, confirm (LAG-ADR-011 phase 3).

Each class has its own staged batch, which stays on disk until the provider confirmed all of
it, so a run stopped by a daily cap or an error resumes where it left off and one class never
blocks the other. Messages carry counts and fixed words only.
"""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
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
    raw_key: str  # age public key whose private half is only the owner's
    ci_key: str  # age public key of the CI, never given the raw class
    keychain: dict[str, str]
    run_records_dirs: list[Path] = field(default_factory=list)
    sources: Path | None = None
    object_bytes: int = 128_000_000
    caps: dict[str, dict[str, int]] = field(default_factory=lambda: dict(DEFAULT_CAPS))

    def __post_init__(self) -> None:
        if not self.raw_key or not self.ci_key or self.raw_key == self.ci_key:
            raise ValueError("raw_key and ci_key must be two different keys")
        for name in CLASSES:
            if self.caps[name]["bytes"] < self.object_bytes + self.object_bytes // 50:
                raise ValueError("daily byte cap is below one object")

    def recipients(self, name: str) -> list[str]:
        """The raw class is for the raw key only (LAG-ADR-011 §2)."""
        return [self.raw_key] if name == "raw" else [self.raw_key, self.ci_key]


def load_config(path: Path) -> Config:
    values: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    values["work_dir"] = Path(values["work_dir"]).expanduser()
    values["run_records_dirs"] = [Path(d).expanduser() for d in values.get("run_records_dirs", [])]
    if values.get("sources"):
        values["sources"] = Path(values["sources"]).expanduser()
    caps = values.get("caps", {})
    values["caps"] = {n: DEFAULT_CAPS[n] | caps.get(n, {}) for n in DEFAULT_CAPS}
    return Config(**values)


def keychain_secret(service: str) -> bytes:
    """Read a base64 secret from the macOS Keychain."""
    command = ["security", "find-generic-password", "-s", service, "-w"]
    out = subprocess.run(command, capture_output=True, check=True).stdout
    return base64.b64decode(out.strip())


def log(message: str) -> None:
    """One dated line on stderr, which is the file the schedule keeps."""
    print(f"{datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ} tempo-backup: {message}", file=sys.stderr)


def notify(message: str) -> None:
    """Local alert. `message` must be a fixed text."""
    log(message)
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
        self.own = self.work / "tempo-backup.d"  # the only folder this job deletes in
        self.state = self.work / "state.json"
        self.summary: dict[str, Any] = {"uploaded": {n: 0 for n in CLASSES}, "capped": []}
        self.summary |= {"errors": {}, "missing": 0, "failed": [], "broken_links": 0}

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

    def _prepare(self, sources: list[Any]) -> None:
        """Check the work folder before anything in it is deleted."""
        work = self.work.resolve()
        for root in [s.root for s in sources] + self.config.run_records_dirs:
            if work.is_relative_to(root.resolve()) or root.resolve().is_relative_to(work):
                raise ValueError("work_dir overlaps a source")
        marker = self.own / ".tempo-backup"
        if self.own.exists() and not marker.exists() and any(self.own.iterdir()):
            raise ValueError("work folder was not created by this job")
        self.own.mkdir(mode=0o700, parents=True, exist_ok=True)
        marker.touch()

    def _staging(self, name: str) -> Path:
        return self.own / f"staging-{name}"

    def _discard(self, staging: Path) -> None:
        # pending.json goes first: a folder without it is never resumed.
        (staging / "pending.json").unlink(missing_ok=True)
        shutil.rmtree(staging, ignore_errors=True)

    def _fingerprint(self, name: str) -> str:
        """Which keys a staged batch was built with."""
        public = self.signing_key.public_key().public_bytes_raw().hex()
        text = json.dumps([self.config.recipients(name), public])
        return hashlib.sha256(text.encode()).hexdigest()

    def _waiting(self, name: str) -> bool:
        """True when an unconfirmed batch of this class is staged."""
        staging = self._staging(name)
        try:
            pending = json.loads((staging / "pending.json").read_text())
            batch, previous = pending["batch"], pending["previous_batch"][name]
            progress = staging / "progress.json"
            keys = json.loads(progress.read_text())["keys"] if progress.exists() else None
        except (OSError, ValueError, KeyError, TypeError):
            self._discard(staging)  # never finished, or damaged
            return False
        head = load_state(self.state)["last_batch"].get(name)
        # Confirmed just before an interruption, built on a state that is gone, or for
        # keys that were replaced: nothing here may be confirmed, so stage it again.
        if head == batch or head != previous or keys not in (None, self._fingerprint(name)):
            self._discard(staging)
            return False
        return True

    def _split(self, names: list[str], sources: list[Any]) -> None:
        """Stage new batches for the classes that have none waiting."""
        out = self.own / "split"
        shutil.rmtree(out, ignore_errors=True)
        configured = frozenset()
        if self.config.sources is not None:
            configured = frozenset(i["name"] for i in json.loads(self.config.sources.read_text()))
        result = split(
            sources, self.config.run_records_dirs, self.state, out, configured=configured
        )
        self.summary["broken_links"] = result["broken_links"]
        for kind, count in result["errors"].items():
            self.summary["errors"][kind] = self.summary["errors"].get(kind, 0) + count
        self.summary["missing"] = result["missing_known"]
        for name in names:
            staging = self._staging(name)
            staging.mkdir(mode=0o700)
            os.replace(out / name, staging / name)
            # Written last and atomically: its presence means the batch is complete.
            write_json(staging / "pending.json", json.loads((out / "pending.json").read_text()))
        shutil.rmtree(out)

    def _progress(self, name: str) -> dict[str, Any]:
        """Load the progress of a staged batch, building its objects first if needed."""
        staging = self._staging(name)
        progress_path = staging / "progress.json"
        objects_dir = staging / "objects"
        if progress_path.exists():
            return json.loads(progress_path.read_text())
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
            self.config.recipients(name),
            self.signing_key,
            self.encrypt,
        )
        digests = {n: _sha256(objects_dir / n) for n in names}
        progress = {"objects": names, "sha256": digests, "sent": [], "bytes": 0}
        progress["keys"] = self._fingerprint(name)
        write_json(progress_path, progress)
        return progress

    def _send(self, name: str) -> None:
        """Upload the staged batch of one class and confirm it once all objects are up."""
        staging = self._staging(name)
        progress_path = staging / "progress.json"
        objects_dir = staging / "objects"
        with _staged():
            progress = self._progress(name)
        for file in progress["objects"]:
            if file in progress["sent"]:
                continue
            with _staged():
                body = (objects_dir / file).read_bytes()
                if hashlib.sha256(body).hexdigest() != progress["sha256"][file]:
                    raise objects.Damaged("staged object changed")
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
        self._discard(staging)

    def _attempt(self, name: str) -> None:
        try:
            self._send(name)
        except objects.Damaged as exc:
            self._discard(self._staging(name))  # the next run reads the sources again
            self.summary["failed"].append(describe(exc))
        except Exception as exc:  # a failing class does not block the other
            self.summary["failed"].append(describe(exc))

    def run(self) -> dict[str, Any]:
        sources = load_sources(self.config.sources)
        self._prepare(sources)
        waiting = [name for name in CLASSES if self._waiting(name)]
        for name in waiting:  # send first: a failing split must not hold these back
            self._attempt(name)
        fresh = [name for name in CLASSES if name not in waiting]
        if fresh:
            try:
                self._split(fresh, sources)
            except Exception as exc:
                self.summary["failed"].append(describe(exc))
            else:
                for name in fresh:
                    self._attempt(name)
        return self.summary

    def check_stale(self) -> None:
        last = load_state(self.state)["last_raw_confirmed"]
        marker = self.work / "first-run"
        if not marker.exists():
            marker.write_text(self.now().isoformat())
        since = last["at"] if last else marker.read_text()
        if self.now() - datetime.fromisoformat(since.replace("Z", "+00:00")) > STALE_AFTER:
            self.alert("no raw upload confirmed for 3 days")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@contextmanager
def _staged() -> Iterator[None]:
    """A staged file that is missing or unreadable means the batch must be staged again."""
    try:
        yield
    except (FileNotFoundError, ValueError, KeyError) as exc:
        if exc.__class__ is FileNotFoundError and exc.filename == "age":
            raise  # the tool is not installed: the staged batch is fine
        raise objects.Damaged("staged file missing or unreadable") from exc


def describe(exc: Exception) -> str:
    """The class, and the status code of an HTTP error: a message can hold identifiers."""
    code = getattr(exc, "code", None)
    return f"{type(exc).__name__} {code}" if isinstance(code, int) else type(exc).__name__


def run(job: Job) -> int:
    """Run once under a lock and raise the local alerts. 0 complete, 1 partial, 2 failed."""
    job.work.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(job.work / "lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log("another run is active")
            return 1
        try:
            summary = job.run()
        except Exception as exc:  # the class only: a message can hold a path or identifier
            job.alert(f"backup failed: {describe(exc)}")
            job.check_stale()
            log("run finished: exit=2")
            return 2
        for failure in summary["failed"]:
            job.alert(f"backup failed: {failure}")
        job.check_stale()
    if summary["capped"]:
        job.alert("daily upload cap reached")
    if summary["errors"]:
        job.alert("some sources could not be read")
    if summary["missing"]:
        job.alert("a source that should be there is missing")
    print(json.dumps(summary, sort_keys=True))
    partial = summary["capped"] or summary["errors"] or summary["missing"]
    code = 2 if summary["failed"] else 1 if partial else 0
    # The record of the run. Zero record folders means no run record is backed up at all.
    record = summary | {"run_records_dirs": len(job.config.run_records_dirs)}
    log(f"run finished: exit={code} {json.dumps(record, sort_keys=True)}")
    return code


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
