"""knowledge_pack/1: doc-grounded packs with provenance, redaction scan and TTL.

Only committed docs and contracts are read, never sessions or traces. Packs are
written under ``.storage/`` and consumers treat them as read-only.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from tempo_data.verify_common import validate_payload

SCHEMA = "knowledge_pack.schema.json"
DEFAULT_TTL_DAYS = 30
GENERATOR = "tempo-palavras"

_MARKDOWN = re.compile(r"(AGENTS\.md|docs/(intent\.md|vision/[^/]+\.md|adr/[^/]+\.md))")
_CONTRACT = re.compile(r"docs/(milestones|specs|tasks)/[^/]+\.ya?ml")
_HOME_PATH = re.compile(r"/(Users|home)/[A-Za-z0-9_.-]+")
_TIME = "%Y-%m-%dT%H:%M:%SZ"

Scanner = Callable[[str, Path], dict[str, Any]]


class PackError(Exception):
    """The pack cannot be emitted or trusted."""


def gitleaks_scan(text: str, repo_root: Path) -> dict[str, Any]:
    """Scan the pack content with gitleaks; anything but a clean run fails closed."""
    with tempfile.TemporaryDirectory() as tmp:
        content = Path(tmp) / "content"
        content.mkdir()
        (content / "pack.txt").write_text(text, encoding="utf-8")
        report = Path(tmp) / "report.json"
        cmd = ["gitleaks", "detect", "--no-git", "--no-banner", "--redact"]
        cmd += ["--source", str(content), "--report-format", "json", "--report-path", str(report)]
        config = repo_root / ".gitleaks.toml"
        if config.is_file():
            cmd += ["--config", str(config.resolve())]
        try:
            version = subprocess.run(
                ["gitleaks", "version"], capture_output=True, text=True, check=True, timeout=30
            ).stdout.strip()
            code = subprocess.run(cmd, capture_output=True, check=False, timeout=120).returncode
            raw = report.read_bytes()
            findings = len(json.loads(raw) or [])
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise PackError(f"redaction scanner unavailable: {type(exc).__name__}") from exc
    if code != 0 or findings:
        raise PackError(f"redaction scan found {findings} finding(s)")
    return {
        "scanner": "gitleaks",
        "scanner_version": version,
        "findings": 0,
        "report_sha256": hashlib.sha256(raw).hexdigest(),
    }


def _git(repo_root: Path, *args: str) -> bytes:
    result = subprocess.run(
        ["git", "-C", str(repo_root), *args], capture_output=True, check=False, timeout=60
    )
    if result.returncode:
        raise PackError(f"git {args[0]} failed")
    return result.stdout


def _is_source(path: str) -> bool:
    return bool(_MARKDOWN.fullmatch(path) or _CONTRACT.fullmatch(path))


def _entry(number: int, title: str, content: str) -> dict[str, Any]:
    return {
        "id": str(number),
        "title": title,
        "content": content,
        "tokens_est": max(1, len(content) // 4),
    }


def build_source(path: str, data: bytes) -> dict[str, Any] | None:
    """Derive one ``sources[]`` item from file bytes, or None for an empty document."""
    text = data.decode("utf-8")
    name = PurePosixPath(path).name
    if _CONTRACT.fullmatch(path):
        doc = yaml.safe_load(text)
        if not isinstance(doc, dict):
            raise PackError(f"contract is not a mapping: {path}")
        symbol = str(doc.get("id") or name)
        kind = "schema"
        entries = [_entry(1, str(doc.get("title") or symbol), text.strip())]
    else:
        front: dict[str, Any] = {}
        body = text
        match = re.match(r"---\n(.*?)\n---\n", text, re.DOTALL)
        if match:
            front = yaml.safe_load(match.group(1)) or {}
            body = text[match.end() :]
        heading = re.search(r"^# (.+)$", body, re.MULTILINE)
        symbol = str(front.get("id") or (heading.group(1).strip() if heading else name))
        kind = "section"
        entries = []
        for chunk in re.split(r"(?m)^(?=## )", body):
            if chunk.strip():
                title = chunk.strip().splitlines()[0].lstrip("# ").strip() or symbol
                entries.append(_entry(len(entries) + 1, title, chunk.strip()))
    if not entries:
        return None
    return {
        "path": path,
        "sha256": hashlib.sha256(data).hexdigest(),
        "anchor_symbol": symbol,
        "kind": kind,
        "entries": entries,
    }


def _version(sources: list[dict[str, Any]]) -> str:
    joined = "".join(f"{s['path']}\0{s['sha256']}\n" for s in sources)
    return hashlib.sha256(joined.encode()).hexdigest()


def _check_content(sources: list[dict[str, Any]]) -> str:
    text = "\n".join(
        f"{s['path']}\n{s['anchor_symbol']}\n" + "\n".join(e["content"] for e in s["entries"])
        for s in sources
    )
    if _HOME_PATH.search(text):
        raise PackError("a local home path is present in the sources")
    return text


def _slice_paths(sources: list[dict[str, Any]], slice_id: str) -> list[dict[str, Any]]:
    """Keep the named spec or task, its linked tasks or spec, and AGENTS.md."""
    contracts = {
        s["anchor_symbol"]: yaml.safe_load(s["entries"][0]["content"])
        for s in sources
        if _CONTRACT.fullmatch(s["path"])
    }
    if slice_id not in contracts:
        raise PackError(f"unknown slice id: {slice_id}")
    doc = contracts[slice_id]
    wanted = {slice_id, doc.get("spec"), *(doc.get("tasks") or [])}
    return [s for s in sources if s["anchor_symbol"] in wanted or s["path"] == "AGENTS.md"]


def build_pack(
    repo_root: Path,
    repo: str,
    scope: str,
    *,
    slice_id: str | None = None,
    ttl_days: int = DEFAULT_TTL_DAYS,
    now: datetime | None = None,
    scanner: Scanner = gitleaks_scan,
) -> dict[str, Any]:
    if (scope == "slice") != bool(slice_id):
        raise PackError("slice_id is required for scope slice and only for it")
    commit = _git(repo_root, "rev-parse", "HEAD").decode().strip()
    names = _git(repo_root, "ls-tree", "-r", "--name-only", "HEAD").decode().splitlines()
    built = (
        build_source(p, _git(repo_root, "show", f"HEAD:{p}"))
        for p in sorted(names)
        if _is_source(p)
    )
    sources = [s for s in built if s]
    if slice_id:
        sources = _slice_paths(sources, slice_id)
    if not sources:
        raise PackError("no committed docs or contracts to pack")
    report = scanner(_check_content(sources), repo_root)
    version = _version(sources)
    pack = {
        "schema_version": "knowledge_pack/1",
        "pack_id": "-".join(filter(None, [repo, scope, slice_id, version[:12]])),
        "version": version,
        "repo": repo,
        "scope": scope,
        "generated_at": (now or datetime.now(UTC)).strftime(_TIME),
        "ttl_days": ttl_days,
        "redacted": True,
        "redaction_report": report,
        "provenance": {"commit_sha": commit, "generator": GENERATOR},
        "sources": sources,
    }
    if slice_id:
        pack["slice_id"] = slice_id
    validate_payload(SCHEMA, pack)
    return pack


def verify_pack(pack: dict[str, Any], repo_root: Path, *, now: datetime | None = None) -> None:
    """Refuse a pack that is invalid, expired, stale or edited after generation."""
    try:
        validate_payload(SCHEMA, pack)
        generated = datetime.strptime(pack["generated_at"], _TIME).replace(tzinfo=UTC)
    except Exception as exc:
        raise PackError(f"invalid pack: {type(exc).__name__}") from exc
    if (now or datetime.now(UTC)) > generated + timedelta(days=pack["ttl_days"]):
        raise PackError("pack expired")
    root = repo_root.resolve()
    for source in pack["sources"]:
        path = source["path"]
        file = (root / path).resolve()
        if not _is_source(path) or ".." in path or not file.is_relative_to(root):
            raise PackError(f"source outside the allowed set: {path}")
        if not file.is_file():
            raise PackError(f"source missing: {path}")
        if build_source(path, file.read_bytes()) != source:
            raise PackError(f"source changed or pack edited: {path}")
    if pack["version"] != _version(pack["sources"]):
        raise PackError("pack version does not match its sources")


def write_pack(pack: dict[str, Any], out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{pack['pack_id']}.json"
    path.write_text(json.dumps(pack, indent=2) + "\n", encoding="utf-8")
    return path
