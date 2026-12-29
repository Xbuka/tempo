"""TEM-S-012: knowledge_pack/1 generation and fail-closed verification."""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tempo_data.palavras.cli import main
from tempo_data.palavras.knowledge import PackError, build_pack, verify_pack
from tempo_data.verify_common import validate_payload

NOW = datetime(2026, 12, 29, tzinfo=UTC)
REPORT = {"scanner": "gitleaks", "scanner_version": "8", "findings": 0, "report_sha256": "a" * 64}


def scan_clean(_text: str, _root: Path) -> dict:
    return dict(REPORT)


def git(root: Path, *args: str) -> None:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", "-C", str(root), *identity, *args], check=True, capture_output=True)


def make_repo(root: Path, extra: dict[str, str] | None = None) -> Path:
    files = {
        "AGENTS.md": "# Agents\n\nRead first.\n\n## Commands\nRun tests.\n",
        "docs/intent.md": "---\nid: INT-1\n---\n# Intent\n\nShip verified changes.\n",
        "docs/specs/S-1.yaml": "id: S-1\ntitle: A spec\ntasks:\n  - T-1\n",
        "docs/tasks/T-1.yaml": "id: T-1\nspec: S-1\ntitle: A task\n",
        "docs/tasks/T-2.yaml": "id: T-2\nspec: S-2\ntitle: Other\n",
        "src/code.py": "print()\n",
        **(extra or {}),
    }
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "fixture")
    return root


def build(root: Path, scope: str = "repo", **kwargs):
    return build_pack(root, "tempo", scope, now=NOW, scanner=scan_clean, **kwargs)


def test_pack_is_valid_deterministic_and_docs_only(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    (root / "docs/untracked.md").write_text("# draft\n")
    pack = build(root)
    validate_payload("knowledge_pack.schema.json", pack)
    assert pack == build(root)
    assert [s["path"] for s in pack["sources"]] == [
        "AGENTS.md",
        "docs/intent.md",
        "docs/specs/S-1.yaml",
        "docs/tasks/T-1.yaml",
        "docs/tasks/T-2.yaml",
    ]
    assert pack["sources"][1]["anchor_symbol"] == "INT-1"
    verify_pack(pack, root, now=NOW)


def test_slice_scope_keeps_the_spec_and_its_tasks(tmp_path: Path) -> None:
    pack = build(make_repo(tmp_path), "slice", slice_id="S-1")
    assert [s["anchor_symbol"] for s in pack["sources"]] == ["Agents", "S-1", "T-1"]
    assert pack["slice_id"] == "S-1"


def test_refuses_expired_stale_edited_and_unredacted(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    pack = build(root)
    with pytest.raises(PackError, match="expired"):
        verify_pack(pack, root, now=NOW + timedelta(days=31))

    edited = copy.deepcopy(pack)
    edited["sources"][0]["entries"][0]["content"] = "injected"
    outside = copy.deepcopy(pack)
    outside["sources"][0]["path"] = "src/code.py"
    unredacted = {**pack, "redacted": False}
    unsourced = copy.deepcopy(pack)
    del unsourced["sources"][0]["sha256"]
    for bad in (edited, outside, unredacted, unsourced):
        with pytest.raises(PackError):
            verify_pack(bad, root, now=NOW)

    (root / "docs/intent.md").write_text("# Intent\n\nChanged.\n")
    with pytest.raises(PackError, match="changed"):
        verify_pack(pack, root, now=NOW)


def test_refuses_home_paths_and_bad_scope(tmp_path: Path) -> None:
    root = make_repo(tmp_path, {"docs/adr/A.md": "# A\n\nSee /Users/someone/notes.\n"})
    with pytest.raises(PackError, match="home path"):
        build(root)
    with pytest.raises(PackError, match="slice_id"):
        build(root, slice_id="S-1")


def test_scanner_unavailable_fails_closed(tmp_path: Path, monkeypatch) -> None:
    root = make_repo(tmp_path)
    real_git = shutil.which("git")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "git").symlink_to(real_git)
    monkeypatch.setenv("PATH", str(bin_dir))
    with pytest.raises(PackError, match="unavailable"):
        build_pack(root, "tempo", "repo", now=NOW)


@pytest.mark.skipif(not shutil.which("gitleaks"), reason="gitleaks not installed")
def test_real_scanner_blocks_a_secret(tmp_path: Path) -> None:
    token = "ghp_" + "a1B2c3D4e5F6g7H8i9J0" + "k1L2m3N4o5P6"
    root = make_repo(tmp_path, {"docs/adr/A.md": f"# A\n\ntoken = {token}\n"})
    with pytest.raises(PackError, match="finding"):
        build_pack(root, "tempo", "repo", now=NOW)


def test_cli_refusal_exits_nonzero(tmp_path: Path, capsys) -> None:
    pack = tmp_path / "pack.json"
    pack.write_text(json.dumps({"schema_version": "knowledge_pack/1"}))
    assert main(["verify-pack", str(pack), "--repo-root", str(tmp_path)]) == 1
    assert "refused" in capsys.readouterr().err
