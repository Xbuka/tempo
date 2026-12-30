"""One backup object: fixed header, Ed25519 signature, age ciphertext (LAG-ADR-012).

The ciphertext is a gzipped tar of the class manifest and its payloads. The signature covers
header and ciphertext, so it is verified before any private key is used.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import tarfile
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

MAGIC = b"TEMPOBK1"
_CLASS_BYTE = {"raw": b"R", "run_record": b"C"}
_SIGNATURE = 64
_HEADER = len(MAGIC) + 1
MANIFEST = "manifest.json"

Encrypt = Callable[[bytes, list[str]], bytes]


def age_encrypt(plain: bytes, recipients: list[str]) -> bytes:
    command = ["age", "--encrypt"]
    for recipient in recipients:
        command += ["--recipient", recipient]
    return subprocess.run(command, input=plain, capture_output=True, check=True).stdout


def age_decrypt(cipher: bytes, identity: Path) -> bytes:
    command = ["age", "--decrypt", "--identity", str(identity)]
    return subprocess.run(command, input=cipher, capture_output=True, check=True).stdout


def _tar(manifest: dict[str, Any], payloads: list[tuple[str, bytes]]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", compresslevel=6) as tar:
        items = [(MANIFEST, json.dumps(manifest, sort_keys=True).encode()), *payloads]
        for name, data in items:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class Damaged(RuntimeError):
    """A staged file is not what was written. The batch is staged again."""


def _groups(set_dir: Path, entries: list[dict[str, Any]], limit: int):
    """Yield (entries, payloads) of at most `limit` plaintext bytes; big entries are parted."""
    group: list[dict[str, Any]] = []
    payloads: list[tuple[str, bytes]] = []
    size = 0
    for entry in entries:
        parts = max(1, -(-entry["length"] // limit))
        digest = hashlib.sha256()
        with open(set_dir / entry["payload"], "rb") as fh:
            for part in range(parts):
                data = fh.read(limit)
                digest.update(data)
                if group and size + len(data) > limit:
                    yield group, payloads
                    group, payloads, size = [], [], 0
                name = f"{entry['payload']}.{part:04d}"
                group.append(entry | {"payload": name, "part": part, "parts": parts})
                payloads.append((name, data))
                size += len(data)
        if digest.hexdigest() != entry["sha256"]:
            raise Damaged("staged payload changed")
    yield group, payloads  # the last group, or one empty object for an empty batch


def build(
    set_dir: Path,
    manifest: dict[str, Any],
    out_dir: Path,
    limit: int,
    recipients: list[str],
    signing_key: Ed25519PrivateKey,
    encrypt: Encrypt = age_encrypt,
) -> list[str]:
    """Write the signed, encrypted objects of one class and return their file names."""
    total = sum(1 for _ in _groups(set_dir, manifest["entries"], limit))
    names = []
    header = MAGIC + _CLASS_BYTE[manifest["class"]]
    for index, (entries, payloads) in enumerate(_groups(set_dir, manifest["entries"], limit)):
        part = manifest | {"entries": entries, "object": index, "objects": total}
        cipher = encrypt(_tar(part, payloads), recipients)
        name = f"{index:05d}"
        with open(out_dir / name, "wb") as fh:
            fh.write(header + signing_key.sign(header + cipher) + cipher)
            fh.flush()
            os.fsync(fh.fileno())
        names.append(name)
    return names


def object_name() -> str:
    """Opaque: it says nothing about the machine, repository or content."""
    return uuid.uuid4().hex


def open_object(
    data: bytes, verify_key: Ed25519PublicKey, decrypt: Callable[[bytes], bytes]
) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Verify, then decrypt. Raises on any bad header, signature or content."""
    if len(data) < _HEADER + _SIGNATURE or data[: len(MAGIC)] != MAGIC:
        raise ValueError("bad header")
    header, signature = data[:_HEADER], data[_HEADER : _HEADER + _SIGNATURE]
    cipher = data[_HEADER + _SIGNATURE :]
    verify_key.verify(signature, header + cipher)
    with tarfile.open(fileobj=io.BytesIO(decrypt(cipher)), mode="r:gz") as tar:
        # Members are read into memory; nothing is extracted by tar itself.
        files = {m.name: tar.extractfile(m).read() for m in tar.getmembers() if m.isfile()}
    manifest = json.loads(files.pop(MANIFEST))
    if _CLASS_BYTE.get(manifest.get("class")) != header[-1:]:
        raise ValueError("class does not match header")
    return manifest, files
