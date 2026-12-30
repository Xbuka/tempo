"""Gate for the records class: CI can decrypt it, so a record must be proven clean."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import jsonschema

from tempo_data.medallion import redact_text

_HOME = re.compile(r"(?i)(/Users/[^/\s\"']+|/home/[^/\s\"']+|/root/|(?<![\w.])~/|[A-Z]:\\Users\\)")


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


class RecordGate:
    def __init__(self, schema_path: Path) -> None:
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        self._validator = jsonschema.Draft202012Validator(schema)
        self._home = str(Path.home())

    def reject_reason(self, data: bytes) -> str | None:
        """Return why the record must stay raw-only, or None. Never quotes the record."""
        try:
            payload = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return "not_json"
        if not self._validator.is_valid(payload):
            return "schema"
        for text in _strings(payload):
            if _HOME.search(text) or (len(self._home) > 1 and self._home in text):
                return "home_path"
            if redact_text(text)[1]:
                return "secret"
        # `"token": "..."` spans a key and a value, so scan the serialised form too.
        if redact_text(json.dumps(payload))[1]:
            return "secret"
        return None
