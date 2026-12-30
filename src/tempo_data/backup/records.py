"""Gate for the records class: CI can decrypt it, so it receives only what is proven clean.

Free text is never passed on: `acceptance.command` and `artifacts[].path` are replaced by
their hash, and the few remaining open strings must look like plain identifiers. The full
record travels in the raw class. The record is also rejected when a detector finds a
credential, home path or private host anywhere in it.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import jsonschema

from tempo_data.medallion import redact_text

MAX_BYTES = 1_000_000
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/+\-\[\]]{0,99}")
_TIMESTAMP = re.compile(r"\d{4}-\d\d-\d\d[Tt ]\d\d:\d\d(:\d\d(\.\d+)?)?([Zz]|[+-]\d\d:?\d\d)?")
_HOME = re.compile(
    r"(?i)(/Users/|/home/|/root\b|/Volumes/|/private/var/|%2F(Users|home)%2F"
    r"|-(Users|home)-|(?<![\w.])~[\w.-]*/|[A-Z]:\\Users\\|\$\{?HOME\b)"
)
_SECRET = re.compile(
    r"(?i)("
    r"[A-Z0-9_.-]*(token|secret|passw(or)?d|passphrase|api_?key|access_?key|private_?key"
    r"|credential|cookie|authorization)[A-Z0-9_.-]*[\"']?\s*[:=]"
    r"|--?(password|token|secret|api-?key|user)(\s|=)|\s-u\s+\S+:\S+"
    r"|github_pat_|gh[pousr]_[A-Za-z0-9]{6}|glpat-|hf_[A-Za-z0-9]{10}|xox[abprs]-"
    r"|AKIA[0-9A-Z]{12}|ASIA[0-9A-Z]{12}|AIza[0-9A-Za-z_-]{20}|sk-[A-Za-z0-9_-]{8}"
    r"|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}|AGE-SECRET-KEY-|-----BEGIN"
    r"|\b(Basic|Bearer)\s+[A-Za-z0-9._+/=-]{8,}"
    r"|://[^/\s\"']*:[^/\s\"']*@"
    r")"
)
_HOST = re.compile(
    r"(?i)(\b(10|192\.168|172\.(1[6-9]|2\d|3[01])|100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7]))"
    r"(\.\d{1,3}){2,3}\b|\b[\w-]+\.(lan|local|internal|home\.arpa|ts\.net)\b"
    r"|\bocid1\.)"
)


class Rejected(ValueError):
    """The record stays raw-only. The message is a fixed reason, never record content."""


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    # json.loads keeps the last duplicate, which would hide the earlier value from the scan.
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise Rejected("duplicate_key")
    return dict(pairs)


def _withheld(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


class RecordGate:
    def __init__(self, schema_path: Path) -> None:
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        self._validator = jsonschema.Draft202012Validator(schema)
        self._home = str(Path.home())

    def _scan(self, text: str) -> None:
        if _HOME.search(text) or (len(self._home) > 1 and self._home in text):
            raise Rejected("home_path")
        if _SECRET.search(text) or redact_text(text)[1]:
            raise Rejected("secret")
        if _HOST.search(text):
            raise Rejected("private_host")

    def clean(self, data: bytes) -> bytes:
        """Return the bytes CI may read, or raise Rejected."""
        if len(data) > MAX_BYTES:
            raise Rejected("too_large")
        try:
            payload = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_keys)
            if not self._validator.is_valid(payload):
                raise Rejected("schema")
            for text in _strings(payload):
                self._scan(text)
            for name in ("repo", "agent", "provider", "model"):
                if not _IDENTIFIER.fullmatch(payload[name]):
                    raise Rejected("free_text")
            for name in ("started_at", "finished_at"):
                if payload[name] is not None and not _TIMESTAMP.fullmatch(payload[name]):
                    raise Rejected("free_text")
            acceptance = payload["acceptance"]
            acceptance["command"] = _withheld(acceptance["command"])
            for artifact in payload["artifacts"]:
                artifact["path"] = _withheld(artifact["path"])
            # Serialise what was checked, never the original bytes.
            return json.dumps(payload, sort_keys=True, allow_nan=False).encode("utf-8")
        except Rejected:
            raise
        except (ValueError, RecursionError, TypeError, KeyError) as exc:
            raise Rejected("not_json") from exc
