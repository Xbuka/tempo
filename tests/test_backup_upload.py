"""Encrypt, sign, upload, confirm and restore (TEM-S-016, LAG-ADR-011/012)."""

from __future__ import annotations

import base64
import json
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tempo_data.backup import objects
from tempo_data.backup import run as run_module
from tempo_data.backup.oci import Uploader
from tempo_data.backup.restore import restore
from tempo_data.backup.run import Config, Job, load_config, run
from tempo_data.backup.split import load_state

RAW_KEY, CI_KEY = "age1rawexample", "age1ciexample"


def _fake_encrypt(plain: bytes, recipients: list[str]) -> bytes:
    return ",".join(recipients).encode() + b"\n" + plain[::-1]


def _fake_decrypt(cipher: bytes) -> bytes:
    return cipher.split(b"\n", 1)[1][::-1]


class Lab:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.logs = tmp / "logs"
        self.logs.mkdir()
        self.sources = tmp / "sources.json"
        entries = [{"name": "claude", "kind": "jsonl", "root": str(self.logs)}]
        (tmp / "empty").mkdir()
        entries += [
            {"name": n, "kind": "files", "root": str(tmp / "empty")}
            for n in ("pi", "antigravity_brain", "opencode")
        ]
        self.sources.write_text(json.dumps(entries))
        self.key = Ed25519PrivateKey.generate()
        self.bucket: dict[str, list[bytes]] = {"raw-b": [], "rec-b": []}
        self.fail: set[str] = set()
        self.alerts: list[str] = []
        self.time = datetime(2026, 1, 1, tzinfo=UTC)
        self.caps = {
            "raw": {"objects": 50, "bytes": 10_000_000},
            "run_record": {"objects": 50, "bytes": 10_000_000},
        }

    def put(self, bucket: str, name: str, body: bytes) -> None:
        if bucket in self.fail:
            raise ConnectionError("secret detail")
        assert len(name) == 32
        self.bucket[bucket].append(body)

    def config(self, object_bytes: int = 1000) -> Config:
        return Config(
            work_dir=self.tmp / "work",
            region="sa-saopaulo-1",
            namespace="ns",
            tenancy="t",
            user="u",
            fingerprint="f",
            buckets={"raw": "raw-b", "run_record": "rec-b"},
            raw_key=RAW_KEY,
            ci_key=CI_KEY,
            keychain={},
            sources=self.sources,
            object_bytes=object_bytes,
            caps=self.caps,
        )

    def run(self, object_bytes: int = 1000) -> int:
        job = Job(self.config(object_bytes), self.put, self.key, _fake_encrypt)
        job.alert = self.alerts.append
        job.now = lambda: self.time
        return run(job)

    def restore(self, bucket: str, out: str = "out") -> dict:
        folder = self.tmp / f"dl-{out}"
        folder.mkdir()
        for index, body in enumerate(self.bucket[bucket]):
            (folder / str(index)).write_bytes(body)
        files = sorted(folder.iterdir())
        return restore(files, self.tmp / out, self.key.public_key(), _fake_decrypt)


@pytest.fixture
def lab(tmp_path: Path) -> Lab:
    return Lab(tmp_path)


def test_a_run_uploads_both_classes_and_restores_the_bytes(lab: Lab) -> None:
    content = b"".join(b'{"n":%d}\n' % i for i in range(400))
    (lab.logs / "a.jsonl").write_bytes(content)
    assert lab.run() == 0
    assert len(lab.bucket["raw-b"]) > 2 and len(lab.bucket["rec-b"]) == 1
    assert not list((lab.tmp / "work" / "tempo-backup.d").glob("staging-*"))
    result = lab.restore("raw-b")
    assert (result["bad_objects"], result["mismatched"], result["incomplete_batches"]) == (0, 0, 0)
    [restored] = (lab.tmp / "out").rglob("a.jsonl")
    assert restored.read_bytes() == content
    state = load_state(lab.tmp / "work" / "state.json")
    assert state["last_raw_confirmed"]["at"] == "2026-01-01T00:00:00Z"


def test_a_capped_run_resumes_and_still_sends_records_daily(lab: Lab) -> None:
    (lab.logs / "a.jsonl").write_bytes(b'{"n":1}\n' * 500)
    lab.caps["raw"] = {"objects": 2, "bytes": 10_000_000}
    assert lab.run() == 1
    assert len(lab.bucket["raw-b"]) == 2 and len(lab.bucket["rec-b"]) == 1
    assert "daily upload cap reached" in lab.alerts
    assert load_state(lab.tmp / "work" / "state.json")["files"] == {}

    lab.time += timedelta(days=1)
    lab.run()
    assert len(lab.bucket["raw-b"]) == 4 and len(lab.bucket["rec-b"]) == 2

    lab.time += timedelta(days=1)
    assert lab.run() == 0
    assert lab.restore("raw-b")["incomplete_batches"] == 0
    assert load_state(lab.tmp / "work" / "state.json")["files"]


def test_a_failed_upload_confirms_nothing_and_leaks_nothing(
    lab: Lab, capsys: pytest.CaptureFixture[str]
) -> None:
    (lab.logs / "a.jsonl").write_text("{}\n")
    lab.fail.add("raw-b")
    assert lab.run() == 2
    assert load_state(lab.tmp / "work" / "state.json")["files"] == {}
    assert len(lab.bucket["rec-b"]) == 1  # records are not blocked by raw
    assert lab.alerts == ["backup failed: ConnectionError"]
    assert "secret detail" not in capsys.readouterr().err

    lab.time += timedelta(days=4)
    lab.run()
    assert "no raw upload confirmed for 3 days" in lab.alerts
    lab.fail.clear()
    assert lab.run() == 0
    assert lab.restore("raw-b")["entries"] == 1


def test_a_tampered_object_is_refused_before_decrypting(lab: Lab) -> None:
    (lab.logs / "a.jsonl").write_text("{}\n")
    lab.run()
    body = bytearray(lab.bucket["raw-b"][0])
    body[-1] ^= 1
    called = []
    with pytest.raises(InvalidSignature):
        objects.open_object(bytes(body), lab.key.public_key(), called.append)
    assert called == []
    lab.bucket["raw-b"][0] = bytes(body)
    assert lab.restore("raw-b")["bad_objects"] == 1


def test_keys_must_differ_and_raw_is_never_for_ci(lab: Lab) -> None:
    config = lab.config()
    assert config.recipients("raw") == [RAW_KEY]
    with pytest.raises(ValueError, match="different keys"):
        Config(**(config.__dict__ | {"ci_key": RAW_KEY}))


def test_the_documented_config_loads(tmp_path: Path) -> None:
    text = Path(__file__).parents[1].joinpath("docs/ops/agent-backup.md").read_text()
    path = tmp_path / "config.json"
    path.write_text(text.split("```json\n")[1].split("```")[0])
    assert load_config(path).object_bytes == 128_000_000


@pytest.mark.parametrize("step", ["_discard", "confirm"])
def test_an_interrupted_run_recovers(lab: Lab, monkeypatch: pytest.MonkeyPatch, step: str) -> None:
    (lab.logs / "a.jsonl").write_text("{}\n")

    def crash(*args: object, **kwargs: object) -> None:
        raise KeyboardInterrupt

    def confirm_then_crash(*args: object, **kwargs: object) -> None:
        real_confirm(*args, **kwargs)
        raise KeyboardInterrupt

    real_confirm = run_module.confirm
    with monkeypatch.context() as patch:
        if step == "confirm":
            patch.setattr(run_module, "confirm", confirm_then_crash)
        else:
            patch.setattr(run_module.Job, "_discard", crash)
        with pytest.raises(KeyboardInterrupt):
            lab.run()
    for day in range(1, 3):
        (lab.logs / "a.jsonl").write_text("{}\n" * (day + 1))
        lab.time += timedelta(days=1)
        assert lab.run() == 0
    assert lab.restore("raw-b")["chain_gaps"] == 0


def test_failing_records_do_not_stop_raw(lab: Lab) -> None:
    lab.fail.add("rec-b")
    for day in range(3):
        (lab.logs / "a.jsonl").write_text("{}\n" * (day + 1))
        assert lab.run() == 2
        lab.time += timedelta(days=1)
    assert len(lab.bucket["raw-b"]) == 3


def test_a_missing_batch_shows_as_a_chain_gap(lab: Lab) -> None:
    for day in range(3):
        (lab.logs / "a.jsonl").write_text("{}\n" * (day + 1))
        lab.run()
    del lab.bucket["raw-b"][1]
    assert lab.restore("raw-b")["chain_gaps"] == 1


def test_a_vanished_store_alerts(lab: Lab) -> None:
    (lab.logs / "a.jsonl").write_text("{}\n")
    assert lab.run() == 0
    lab.logs.rename(lab.tmp / "moved")
    assert lab.run() == 1
    assert "a source that should be there is missing" in lab.alerts


def test_a_folder_the_job_did_not_create_is_left_alone(lab: Lab) -> None:
    mine = lab.tmp / "work" / "tempo-backup.d" / "staging-raw" / "keep.txt"
    mine.parent.mkdir(parents=True)
    mine.write_text("mine")
    assert lab.run() == 2 and mine.read_text() == "mine"


def test_the_request_is_create_only_and_signed() -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    request = Uploader("sa-saopaulo-1", "ns", "t/u/f", pem).request("b", "a" * 32, b"body")
    assert request.get_header("If-none-match") == "*"
    assert request.full_url.startswith("https://objectstorage.sa-saopaulo-1.oraclecloud.com/n/ns/")
    signed = (
        f"date: {request.get_header('Date')}\n(request-target): put /n/ns/b/b/o/{'a' * 32}\n"
        "host: objectstorage.sa-saopaulo-1.oraclecloud.com"
    )
    signature = request.get_header("Authorization").split('signature="')[1][:-1]
    key.public_key().verify(
        base64.b64decode(signature), signed.encode(), padding.PKCS1v15(), hashes.SHA256()
    )


@pytest.mark.skipif(not shutil.which("age"), reason="age is installed by `mise install`")
def test_real_age_round_trip(tmp_path: Path) -> None:
    identity = tmp_path / "key.txt"
    subprocess.run(["age-keygen", "-o", str(identity)], check=True, capture_output=True)
    recipient = subprocess.run(
        ["age-keygen", "-y", str(identity)], check=True, capture_output=True, text=True
    ).stdout.strip()
    cipher = objects.age_encrypt(b"payload", [recipient])
    assert b"payload" not in cipher
    assert objects.age_decrypt(cipher, identity) == b"payload"


def _cap_raw(lab: Lab) -> Path:
    (lab.logs / "a.jsonl").write_bytes(b'{"n":1}\n' * 500)
    lab.caps["raw"] = {"objects": 1, "bytes": 10_000_000}
    assert lab.run() == 1
    lab.caps["raw"] = {"objects": 50, "bytes": 10_000_000}
    lab.time += timedelta(days=1)
    return lab.tmp / "work" / "tempo-backup.d" / "staging-raw"


def _assert_recovered(lab: Lab) -> None:
    lab.time += timedelta(days=1)
    assert lab.run() == 0
    [restored] = {p.read_bytes() for p in (lab.tmp / "out").rglob("a.jsonl")} or [None]
    assert restored is None or restored == (lab.logs / "a.jsonl").read_bytes()
    assert load_state(lab.tmp / "work" / "state.json")["files"]


@pytest.mark.parametrize("damage", ["pending", "object", "state", "lost_object", "lost_payload"])
def test_damaged_or_orphaned_staging_is_never_confirmed_and_recovers(lab: Lab, damage: str) -> None:
    staging = _cap_raw(lab)
    if damage == "pending":
        (staging / "pending.json").write_text('{"ba')
    elif damage == "object":
        last = sorted((staging / "objects").iterdir())[-1]
        last.write_bytes(last.read_bytes()[:-5])
        assert lab.run() == 2
        assert load_state(lab.tmp / "work" / "state.json")["files"] == {}
    elif damage == "state":
        (lab.tmp / "work" / "state.json").unlink()
    else:
        if damage == "lost_object":
            sorted((staging / "objects").iterdir())[-1].unlink()
        else:
            (staging / "progress.json").unlink()
            (staging / "raw" / "00000000").unlink()
        assert lab.run() == 2
    _assert_recovered(lab)


def test_new_keys_rebuild_a_waiting_batch(lab: Lab) -> None:
    _cap_raw(lab)
    lab.key = Ed25519PrivateKey.generate()
    before = len(lab.bucket["raw-b"])
    assert lab.run() == 0
    for body in lab.bucket["raw-b"][before:]:
        objects.open_object(body, lab.key.public_key(), _fake_decrypt)


def test_a_failing_split_does_not_hold_a_waiting_batch(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cap_raw(lab)

    def full_disk(*args: object, **kwargs: object) -> None:
        raise OSError("disk")

    monkeypatch.setattr(run_module, "split", full_disk)
    assert lab.run() == 2
    assert load_state(lab.tmp / "work" / "state.json")["files"]
    assert "backup failed: OSError" in lab.alerts


def test_every_run_leaves_a_dated_record_in_the_log(
    lab: Lab, capsys: pytest.CaptureFixture[str]
) -> None:
    (lab.logs / "a.jsonl").write_text("{}\n")
    assert lab.run() == 0
    [line] = capsys.readouterr().err.splitlines()
    stamp, record = line.split(" tempo-backup: run finished: exit=0 ")
    assert datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    assert json.loads(record)["uploaded"]["raw"] == 1
    assert json.loads(record)["run_records_dirs"] == 0
