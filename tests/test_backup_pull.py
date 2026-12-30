"""CI read of the records bucket (TEM-S-018, LAG-ADR-011/012)."""

from __future__ import annotations

import base64
import json
import shutil
from datetime import timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from test_backup_split import _record
from test_backup_upload import Lab, _fake_decrypt

from tempo_data.backup.oci import Uploader
from tempo_data.backup.pull import pull, quarantine_list, safe_name
from tempo_data.backup.sources import Source
from tempo_data.backup.split import split


@pytest.fixture
def lab(tmp_path: Path) -> Lab:
    lab = Lab(tmp_path)
    records = tmp_path / "records"
    records.mkdir()
    (records / "r.json").write_text(json.dumps(_record()))
    config = lab.config
    lab.config = lambda object_bytes=1000: _with_records(config(object_bytes), records)
    return lab


def _with_records(config, records: Path):
    config.run_records_dirs = [records]
    return config


def _pull(lab: Lab, out: str = "pulled", day: str = "2026-01-01", **kwargs):
    bodies = {f"o{i}": body for i, body in enumerate(lab.bucket["rec-b"])}
    listing = [
        {"name": n, "size": len(b), "timeCreated": f"{day}T00:00:00Z"} for n, b in bodies.items()
    ]
    fetched: list[str] = []

    def fetch(name: str, size: int) -> bytes:
        fetched.append(name)
        return bodies[name]

    kwargs.setdefault("now", lab.time + timedelta(hours=1))
    result = pull(listing, fetch, lab.key.public_key(), _fake_decrypt, lab.tmp / out, **kwargs)
    return result, fetched


def _run(lab: Lab) -> None:
    lab.time = lab.time.now(lab.time.tzinfo)  # manifests carry the real clock
    assert lab.run() == 0


def test_records_are_verified_and_written_for_medallion(lab: Lab) -> None:
    (lab.logs / "a.jsonl").write_text("{}\n")
    _run(lab)
    _run(lab)  # an empty daily batch keeps the bucket fresh
    result, _ = _pull(lab)
    assert result["problems"] == [] and result["records"] == 1 and result["batches"] == 2
    [written] = (lab.tmp / "pulled").iterdir()
    assert json.loads(written.read_text())["acceptance"]["command"] == "withheld"


def test_stale_tampered_and_missing_batches_are_reported(lab: Lab) -> None:
    for _ in range(3):
        _run(lab)
    assert _pull(lab, now=lab.time + timedelta(days=5))[0]["problems"] == [
        "stale_records",
        "stale_raw",
    ]
    lab.bucket["rec-b"][1] = lab.bucket["rec-b"][1][:-1] + b"x"
    result, _ = _pull(lab, "second")
    assert result["bad_objects"] == {safe_name("o1"): "signature"}
    assert {"bad_object", "chain_gap"} <= set(result["problems"])


def test_quarantined_objects_are_not_downloaded_and_a_flood_stops_early(
    lab: Lab, tmp_path: Path
) -> None:
    _run(lab)
    listed = tmp_path / "quarantine.txt"
    listed.write_text("# accepted\no0  # junk\n")
    result, fetched = _pull(lab, quarantined=quarantine_list(listed))
    assert fetched == [] and result["objects"] == 0
    lab.bucket["rec-b"] *= 21
    result, fetched = _pull(lab)
    assert result["problems"] == ["flood"] and fetched == []


def test_read_requests_are_signed() -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    url, headers = Uploader("sa-saopaulo-1", "ns", "t/u/f", pem)._signed("get", "/n/ns/b/b/o")
    signed = (
        f"date: {headers['date']}\n(request-target): get /n/ns/b/b/o\n"
        "host: objectstorage.sa-saopaulo-1.oraclecloud.com"
    )
    signature = headers["authorization"].split('signature="')[1][:-1]
    key.public_key().verify(
        base64.b64decode(signature), signed.encode(), padding.PKCS1v15(), hashes.SHA256()
    )
    assert url == "https://objectstorage.sa-saopaulo-1.oraclecloud.com/n/ns/b/b/o"


def test_mac_problems_fail_the_run_and_accepted_batches_close_the_gap(lab: Lab) -> None:
    for _ in range(3):
        _run(lab)
    result, _ = _pull(lab, quarantined={"o1"})
    [gap] = result["missing_batches"]
    assert result["problems"] == ["chain_gap"]
    assert _pull(lab, "again", quarantined={"o1", gap})[0]["problems"] == []
    shutil.rmtree(lab.tmp / "records")
    lab.run()
    assert "mac_missing_source" in _pull(lab, "third")[0]["problems"]


def test_uploader_names_stay_out_of_the_output_and_download_errors_raise(lab: Lab) -> None:
    _run(lab)
    name = "##[add-mask]x jane@example.com"
    listing = [{"name": name, "size": 3, "timeCreated": "2026-01-01T00:00:00Z"}]
    result = pull(listing, lambda *_: b"abc", lab.key.public_key(), _fake_decrypt, lab.tmp / "x")
    assert "jane" not in json.dumps(result)
    assert result["bad_objects"] == {safe_name(name): "content"}

    def broken(*_: object) -> bytes:
        raise TimeoutError

    with pytest.raises(TimeoutError):
        pull(listing, broken, lab.key.public_key(), _fake_decrypt, lab.tmp / "y")


def test_never_present_defaults_are_quiet_and_a_dropped_batch_is_named(lab: Lab) -> None:
    result = split(
        [Source("never", "files", lab.tmp / "none")],
        [],
        lab.tmp / "s.json",
        lab.tmp / "out",
        configured=frozenset(),
    )
    assert result["missing_sources"] == ["never"] and result["missing_known"] == 0
    _run(lab)
    _run(lab)
    lab.bucket["rec-b"].pop(0)
    [gap] = _pull(lab)[0]["missing_batches"]
    assert _pull(lab, "again", quarantined={gap})[0]["problems"] == []
