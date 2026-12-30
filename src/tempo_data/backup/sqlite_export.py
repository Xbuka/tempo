"""Read-only SQLite snapshots and new-or-changed row export (LAG-ADR-012 decision 5)."""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

BACKUP_DEADLINE_S = 600.0


@contextmanager
def snapshot(db_path: Path) -> Iterator[Path]:
    """Copy a live store with the backup API into a private directory, removed on exit."""
    with TemporaryDirectory(prefix="tempo-backup-") as tmp:
        copy = Path(tmp) / "snapshot.db"
        source = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            target = sqlite3.connect(copy)
            try:
                deadline = time.monotonic() + BACKUP_DEADLINE_S

                def check(status: int, remaining: int, total: int) -> None:
                    # Called on busy retries too, so a locked store cannot hang the run.
                    if time.monotonic() > deadline:
                        raise TimeoutError("sqlite backup deadline")

                # One step: paged copies restart whenever another process writes.
                source.backup(target, pages=-1, progress=check)
            finally:
                target.close()
        finally:
            source.close()
        yield copy


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _jsonable(value: Any) -> Any:
    if isinstance(value, bytes):
        return {"$blob": base64.b64encode(value).decode("ascii")}
    return value


def _tables(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    rows = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'table' ORDER BY name"
    ).fetchall()
    # Virtual tables are skipped: their content lives in ordinary shadow tables.
    return [(n, s) for n, s in rows if s and not s.upper().startswith("CREATE VIRTUAL")]


def schema_hash(db_path: Path) -> str:
    conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
    try:
        text = "\n".join(sql for _, sql in _tables(conn))
    finally:
        conn.close()
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _text(value: bytes) -> str | bytes:
    """Keep TEXT that is not UTF-8 as bytes instead of failing the whole store."""
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError:
        return value


def rows(db_path: Path) -> Iterator[tuple[str, str, str]]:
    """Yield (table, row key, row as one JSON line) for every ordinary table."""
    conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
    conn.text_factory = _text
    try:
        for table, _ in _tables(conn):
            info = conn.execute(f"PRAGMA table_info({_quote(table)})").fetchall()
            columns = [c[1] for c in info]
            # SQLite itself says whether a table has a rowid; the SQL text varies.
            if conn.execute(f"PRAGMA table_list({_quote(table)})").fetchone()[4]:
                keys = [c[1] for c in sorted(info, key=lambda c: c[5]) if c[5]]
            else:
                keys = ["_rowid_"]
            select = ", ".join(_quote(c) for c in columns)
            # _rowid_ stays unquoted: a quoted unknown name would be read as a string.
            key_sql = ", ".join(k if k == "_rowid_" else _quote(k) for k in keys)
            query = f"SELECT {key_sql}, {select} FROM {_quote(table)} ORDER BY {key_sql}"
            for row in conn.execute(query):
                key = json.dumps([_jsonable(v) for v in row[: len(keys)]])
                values = {c: _jsonable(v) for c, v in zip(columns, row[len(keys) :], strict=True)}
                line = json.dumps(
                    {"table": table, "key": json.loads(key), "row": values},
                    sort_keys=True,
                    ensure_ascii=False,
                )
                yield table, key, line
    finally:
        conn.close()
