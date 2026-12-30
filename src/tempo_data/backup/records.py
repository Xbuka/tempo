"""Gate for the records class: CI can decrypt it, so it receives only what is proven clean.

The CI copy is built field by field: enumerations, hex identifiers, numbers, timestamps and
names from closed lists. Any other text is replaced, so no free text reaches CI and a new
schema field is dropped until it is added here. The full record travels in the raw class.
A record with a credential, home path or private host is not sent to CI at all.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import jsonschema

from tempo_data.medallion import redact_text

MAX_BYTES = 1_000_000
MAX_TEXT = 4_096  # longer strings are not scanned: some patterns slow down on them
WITHHELD = "withheld"
_REPOS = frozenset(
    [
        "lago",
        "quilombo",
        "chapeleira",
        "escarlate",
        "tempo",
        "capoeira",
        "paje",
        ".github",
        "llm-homelab",
        "agent-harness",
    ]
)
_AGENTS = frozenset(
    ["claude", "codex", "antigravity", "opencode", "pi", "freebuff", "grio", "hkit", "ci", "none"]
)
_PROVIDERS = frozenset(
    ["anthropic", "openai", "google", "antigravity", "openrouter", "local", "none"]
)
# A model name is a family followed only by versions and these words: a local alias can
# carry a client or person name, so any other word is withheld.
_MODEL_PART = (
    r"(\d{1,8}(\.\d{1,3})?[bkm]?|opus|sonnet|haiku|fable|pro|flash|lite|mini|nano|codex|max"
    r"|latest|preview|thinking|coder|instruct|turbo|oss|high|low|medium|next)"
)
_MODEL = re.compile(
    r"none|(claude|gpt|gemini|qwen\d?(\.\d)?|llama|mistral|kimi|glm|deepseek|o[134])"
    rf"(-{_MODEL_PART}){{0,6}}"
)
_RECORD_ID = re.compile(r"run-[0-9a-f]{7,40}-[0-9]{1,9}")
_HEX = re.compile(r"[0-9a-f]{7,64}")
_TIMESTAMP = re.compile(r"\d{4}-\d\d-\d\d[Tt ]\d\d:\d\d(:\d\d(\.\d+)?)?([Zz]|[+-]\d\d:?\d\d)?")
_HOME = re.compile(
    r"(?i)(/Users/|/home/|/root\b|/Volumes/|/private/var/|%2F(Users|home)%2F"
    r"|-(Users|home)-|(?<![\w.])~[\w.-]*/|[A-Z]:\\Users\\|\$\{?HOME\b)"
)
_SECRET = re.compile(
    r"(?i)("
    r"(token|secret|passw(or)?d|passphrase|api_?key|access_?key|private_?key"
    r"|credential|cookie|authorization)[A-Z0-9_.-]{0,40}[\"']?\s{0,4}[:=]"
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


def _listed(value: str, allowed: frozenset[str]) -> str:
    return value if value in allowed else WITHHELD


def _match(value: str | None, pattern: re.Pattern[str]) -> str | None:
    if value is None:
        return None
    if not pattern.fullmatch(value):
        raise Rejected("free_text")
    return value


def _ci_copy(record: dict[str, Any]) -> dict[str, Any]:
    """Build the CI copy from an explicit field list; nothing else is carried over."""
    cost_keys = [
        "tokens_in",
        "tokens_out",
        "cached_tokens",
        "reasoning_tokens",
        "usd",
        "latency_s",
        "quota_units",
        "quota_kind",
    ]
    acceptance = record["acceptance"]
    copy: dict[str, Any] = {
        "schema_version": record["schema_version"],
        "record_id": _match(record["record_id"], _RECORD_ID),
        "repo": _listed(record["repo"], _REPOS),
        "sha": _match(record["sha"], _HEX),
        "workflow": record["workflow"],
        "attempt": record["attempt"],
        "agent": _listed(record["agent"], _AGENTS),
        "provider": _listed(record["provider"], _PROVIDERS),
        "model": record["model"] if _MODEL.fullmatch(record["model"]) else WITHHELD,
        "started_at": _match(record["started_at"], _TIMESTAMP),
        "finished_at": _match(record["finished_at"], _TIMESTAMP),
        "cost": {k: record["cost"][k] for k in cost_keys if k in record["cost"]},
        "acceptance": {
            "command": WITHHELD,
            "exit_code": acceptance["exit_code"],
            "sha256": _match(acceptance["sha256"], _HEX),
        },
        "verdict": record["verdict"],
        "artifacts": [
            {"path": WITHHELD, "sha256": _match(a["sha256"], _HEX)} for a in record["artifacts"]
        ],
    }
    for name in ("owner_interventions", "counterfactual", "cache_mode"):
        if name in record:
            copy[name] = record[name]
    if "parent_record_id" in record:
        copy["parent_record_id"] = _match(record["parent_record_id"], _RECORD_ID)
    return copy


class RecordGate:
    def __init__(self, schema_path: Path) -> None:
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        self._validator = jsonschema.Draft202012Validator(schema)
        self._home = str(Path.home())

    def _scan(self, text: str) -> None:
        if len(text) > MAX_TEXT:
            raise Rejected("too_large")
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
            copy = _ci_copy(payload)
            if not self._validator.is_valid(copy):
                raise Rejected("schema")
            return json.dumps(copy, sort_keys=True, allow_nan=False).encode("utf-8")
        except Rejected:
            raise
        except (ValueError, RecursionError, TypeError, KeyError) as exc:
            raise Rejected("not_json") from exc
