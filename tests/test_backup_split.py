"""Local split of the agent data backup (TEM-S-014, LAG-ADR-011/012)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path

import pytest

from tempo_data.backup import split as split_module
from tempo_data.backup import sqlite_export
from tempo_data.backup.sources import Source, load_sources
from tempo_data.backup.split import confirm, main, split


def _record(command: str = "uv run pytest -q", **extra: object) -> dict:
    record = {
        "schema_version": "run_record/1",
        "record_id": "run-abcdef1-1",
        "repo": "tempo",
        "sha": "abcdef1",
        "workflow": "local",
        "attempt": 1,
        "agent": "claude",
        "provider": "none",
        "model": "none",
        "started_at": None,
        "finished_at": None,
        "cost": {"tokens_in": 0, "tokens_out": 0, "usd": 0},
        "acceptance": {"command": command, "exit_code": 0, "sha256": "0" * 64},
        "verdict": "pass",
        "artifacts": [],
    }
    return record | extra


def _tree(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _manifest(out: Path, name: str) -> dict:
    return json.loads((out / name / "manifest.json").read_text())


def _payloads(out: Path, name: str) -> list[tuple[dict, bytes]]:
    return [(e, (out / name / e["payload"]).read_bytes()) for e in _manifest(out, name)["entries"]]


class Lab:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.logs = tmp_path / "logs"
        self.logs.mkdir()
        self.records = tmp_path / "records"
        self.records.mkdir()
        self.db = tmp_path / "store.db"
        self.state = tmp_path / "state.json"
        self.runs = 0
        self.sources = [
            Source("claude", "jsonl", self.logs, "**/*.jsonl"),
            Source("opencode", "sqlite_rows", self.db),
        ]

    def sql(self, *statements: str) -> None:
        conn = sqlite3.connect(self.db)
        with conn:
            for statement in statements:
                conn.execute(statement)
        conn.close()

    def split(self) -> tuple[Path, dict]:
        self.runs += 1
        out = self.tmp / f"staging{self.runs}"
        return out, split(self.sources, [self.records], self.state, out)


@pytest.fixture
def lab(tmp_path: Path) -> Lab:
    return Lab(tmp_path)


def test_jsonl_sends_segments_and_a_new_generation_after_rewrite(lab: Lab) -> None:
    log = lab.logs / "a.jsonl"
    log.write_bytes(b'{"n":1}\n{"half')
    out, _ = lab.split()
    assert [d for _, d in _payloads(out, "raw")] == [b'{"n":1}\n']

    # Not confirmed yet: the same data is planned again.
    again, _ = lab.split()
    assert [d for _, d in _payloads(again, "raw")] == [b'{"n":1}\n']
    confirm(lab.state, again)

    log.write_bytes(b'{"n":1}\n{"n":2}\n')
    out, _ = lab.split()
    [(entry, data)] = _payloads(out, "raw")
    assert (data, entry["offset"], entry["generation"], entry["order"]) == (b'{"n":2}\n', 8, 0, 1)
    confirm(lab.state, out)
    assert lab.split()[1]["raw"] == 0

    log.write_bytes(b'{"n":9}\n')
    out, _ = lab.split()
    [(entry, data)] = _payloads(out, "raw")
    assert (data, entry["offset"], entry["generation"], entry["order"]) == (b'{"n":9}\n', 0, 1, 0)


def test_sqlite_sends_one_full_copy_then_only_changed_rows(lab: Lab) -> None:
    lab.sql(
        "CREATE TABLE m (id INTEGER PRIMARY KEY, body TEXT, raw BLOB)",
        "CREATE TABLE k (a TEXT, b TEXT, PRIMARY KEY (a, b)) WITHOUT ROWID",
        "INSERT INTO m VALUES (1, 'one', x'00ff'), (2, 'two', NULL)",
        "INSERT INTO k VALUES ('x', 'y')",
    )
    before = hashlib.sha256(lab.db.read_bytes()).hexdigest()
    out, _ = lab.split()
    [(entry, data)] = _payloads(out, "raw")
    assert entry["kind"] == "sqlite_full" and data.startswith(b"SQLite format 3")
    assert hashlib.sha256(lab.db.read_bytes()).hexdigest() == before
    confirm(lab.state, out)
    assert lab.split()[1]["raw"] == 0

    lab.sql("UPDATE m SET body = 'TWO' WHERE id = 2", "INSERT INTO k VALUES ('x', 'z')")
    out, _ = lab.split()
    [(entry, data)] = _payloads(out, "raw")
    changed = [json.loads(line) for line in data.splitlines()]
    assert entry["kind"] == "sqlite_rows" and entry["order"] == 1
    assert [(c["table"], c["key"]) for c in changed] == [("k", ["x", "z"]), ("m", [2])]
    confirm(lab.state, out)

    lab.sql("ALTER TABLE m ADD COLUMN extra TEXT")
    out, _ = lab.split()
    [(entry, _)] = _payloads(out, "raw")
    assert (entry["kind"], entry["generation"]) == ("sqlite_full", 1)


@pytest.mark.parametrize(
    ("record", "reason"),
    [
        (_record(command="pytest /" + "Users/someone/x"), "home_path"),
        (_record(command="cat ~/.netrc"), "home_path"),
        (_record(command="deploy ghp_" + "a" * 20), "secret"),
        (_record(agent="someone@example.com"), "secret"),
        (_record(unknown=1), "schema"),
        ("not json {", "not_json"),
    ],
)
def test_dirty_record_goes_to_raw_only(lab: Lab, record: object, reason: str) -> None:
    text = record if isinstance(record, str) else json.dumps(record)
    (lab.records / "secret-name.json").write_text(text)
    out, summary = lab.split()
    assert summary["rejected"] == {reason: 1} and summary["run_record"] == 0
    assert [d.decode() for _, d in _payloads(out, "raw")] == [text]
    manifest = (out / "run_record" / "manifest.json").read_text()
    assert "secret-name" not in manifest and json.loads(manifest)["rejected"] == 1


def test_clean_record_is_sent_once_and_the_batch_exists_when_empty(lab: Lab) -> None:
    (lab.records / "r.json").write_text(json.dumps(_record()))
    out, summary = lab.split()
    assert summary["run_record"] == 1 and summary["raw"] == 1
    assert _manifest(out, "run_record")["last_raw_confirmed"] is None
    confirm(lab.state, out, last_raw={"at": "2026-12-30T00:00:00Z", "bytes": 10})
    out, summary = lab.split()
    assert summary["run_record"] == 0
    assert _manifest(out, "run_record")["entries"] == []
    assert _manifest(out, "run_record")["last_raw_confirmed"]["bytes"] == 10


def test_sources_are_untouched_and_links_are_not_followed(lab: Lab) -> None:
    (lab.logs / "a.jsonl").write_text("{}\n")
    outside = lab.tmp / "outside.jsonl"
    outside.write_text("{}\n")
    (lab.logs / "link.jsonl").symlink_to(outside)
    (lab.records / "r.json").write_text(json.dumps(_record()))
    before = _tree(lab.logs), _tree(lab.records)
    out, summary = lab.split()
    assert [e["path"].split("/")[-1] for e, _ in _payloads(out, "raw")] == ["a.jsonl", "r.json"]
    assert (_tree(lab.logs), _tree(lab.records)) == before
    assert summary["missing_sources"] == ["opencode"]
    assert (out.stat().st_mode & 0o077) == 0


def test_staging_over_a_source_is_refused(lab: Lab) -> None:
    with pytest.raises(ValueError, match="overlaps"):
        split(lab.sources, [], lab.state, lab.logs / "staging")


def test_cli_prints_counts_without_paths(
    lab: Lab, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    (lab.logs / "a.jsonl").write_text("{}\n")
    lab.db.write_text("not a database")
    config = tmp_path / "sources.json"
    entries = [
        {"name": s.name, "kind": s.kind, "root": str(s.root), "pattern": s.pattern}
        for s in lab.sources
    ]
    entries += [
        {"name": n, "kind": "files", "root": str(tmp_path / "absent")}
        for n in ("pi", "antigravity_brain")
    ]
    config.write_text(json.dumps(entries))
    assert len(load_sources(config)) == 4
    out = tmp_path / "cli-staging"
    args = ["--sources", str(config), "--state", str(lab.state), "--out-dir", str(out)]
    assert main(args) == 1  # the broken store is reported, the rest is staged
    printed = capsys.readouterr().out
    assert json.loads(printed)["raw"] == 1 and str(tmp_path) not in printed


@pytest.mark.parametrize(
    "command",
    [
        "GITHUB_TOKEN=abc123 make",
        "DB_PASSWORD=$x run",
        "AWS_SECRET_ACCESS_KEY=abc run",
        "push github_" + "pat_11ABCDEF",
        "login AKIA" + "ABCDEFGHIJKLMNOP",
        "age -i AGE-SECRET-" + "KEY-1QQQQ",
        "psql postgres://u:p" + "@db/x",
        "curl -u " + "someone:pw http://localhost",
        "tool --password hunter2",
        "ls -Users-someone-code",
        "cat /Volumes/disk/x",
        "ssh box" + ".lan",
        "curl 192." + "168.0.9:8011",
    ],
)
def test_credential_path_and_host_forms_stay_raw_only(lab: Lab, command: str) -> None:
    (lab.records / "r.json").write_text(json.dumps(_record(command=command)))
    out, summary = lab.split()
    assert summary["run_record"] == 0 and sum(summary["rejected"].values()) == 1


def test_records_class_holds_no_free_text(lab: Lab) -> None:
    artifacts = [{"path": "reports/private-name.md", "sha256": "0" * 64}]
    record = _record(command="make client-name", artifacts=artifacts)
    (lab.records / "r.json").write_text(json.dumps(record))
    out, _ = lab.split()
    [(_, data)] = _payloads(out, "run_record")
    assert b"client-name" not in data and b"private-name" not in data
    assert [d for _, d in _payloads(out, "raw")] == [json.dumps(record).encode()]


def test_duplicate_keys_and_hostile_files_do_not_leak_or_stop_the_run(lab: Lab) -> None:
    hidden = json.dumps(_record()).replace('"command":', '"command": "hidden", "command":')
    (lab.records / "a.json").write_text(hidden)
    (lab.records / "b.json").write_text("[" * 200_000)
    (lab.records / "c.json").write_text(json.dumps(_record(record_id="run-abcdef1-1\n")))
    (lab.logs / "a.jsonl").write_text('{"n":1}')
    out, summary = lab.split()
    assert summary["rejected"] == {"duplicate_key": 1, "not_json": 1, "free_text": 1}
    assert summary["run_record"] == 0 and summary["raw"] == 4


def test_classes_confirm_separately_and_batches_chain(lab: Lab) -> None:
    (lab.records / "r.json").write_text(json.dumps(_record()))
    (lab.logs / "a.jsonl").write_text("{}\n")
    first, _ = lab.split()
    confirm(lab.state, first, classes=("run_record",))
    second, summary = lab.split()
    assert summary["run_record"] == 0 and summary["raw"] == 2
    batch = _manifest(first, "raw")["batch"]
    assert _manifest(second, "run_record")["previous_batch"] == batch
    assert _manifest(second, "raw")["previous_batch"] is None


def test_non_utf8_text_does_not_block_a_store(lab: Lab) -> None:
    lab.sql("CREATE TABLE m (b TEXT)", "INSERT INTO m VALUES (cast(x'ff41' AS TEXT))")
    out, summary = lab.split()
    assert summary["raw"] == 1 and summary["errors"] == {}


def test_no_free_text_field_reaches_the_records_class(lab: Lab) -> None:
    record = _record(
        repo="client-acme",
        agent="acme helper",
        provider="nas:8011",
        model="http://nas:8011/v1",
        artifacts=[{"path": "acme.md", "sha256": "0" * 64}],
    )
    (lab.records / "r.json").write_text(json.dumps(record))
    out, summary = lab.split()
    [(_, data)] = _payloads(out, "run_record")
    assert summary["rejected"] == {}
    assert not any(word in data for word in (b"acme", b"nas", b"8011"))

    (lab.records / "r.json").write_text(json.dumps(_record(parent_record_id="client Acme")))
    out, summary = lab.split()
    assert summary["run_record"] == 0 and summary["rejected"] == {"free_text": 1}


def test_long_hostile_text_is_rejected_quickly(lab: Lab) -> None:
    (lab.records / "a.json").write_text(json.dumps(_record(command="token" * 100_000)))
    (lab.records / "b.json").write_text(json.dumps(_record(command="token" * 800)))
    started = time.monotonic()
    assert lab.split()[1]["rejected"].get("too_large") == 1
    assert time.monotonic() - started < 10


def test_a_stale_batch_cannot_be_confirmed(lab: Lab) -> None:
    (lab.logs / "a.jsonl").write_text("{}\n")
    first, _ = lab.split()
    second, _ = lab.split()
    confirm(lab.state, second)
    with pytest.raises(ValueError, match="split again"):
        confirm(lab.state, first)


def test_model_alias_and_source_names_stay_out_of_the_records_class(lab: Lab) -> None:
    (lab.records / "r.json").write_text(json.dumps(_record(model="qwen-AcmeCorp-layoffs")))
    lab.sources.append(Source("acme_merger", "files", lab.tmp / "absent"))
    out, _ = lab.split()
    [(_, data)] = _payloads(out, "run_record")
    assert json.loads(data)["model"] == "withheld"
    assert "acme" not in (out / "run_record" / "manifest.json").read_text().lower()
    assert _manifest(out, "run_record")["missing_sources"] == 2  # the absent database too
    (lab.records / "s.json").write_text(json.dumps(_record(model="claude-sonnet-5-6")))
    out, _ = lab.split()
    assert any(
        json.loads(d)["model"] == "claude-sonnet-5-6" for _, d in _payloads(out, "run_record")
    )


@pytest.mark.parametrize("options", ["WITHOUT ROWID, STRICT", "WITHOUT ROWID -- c"])
def test_without_rowid_is_read_from_sqlite(lab: Lab, options: str) -> None:
    lab.sql(f"CREATE TABLE k (a TEXT PRIMARY KEY, b TEXT) {options}")
    assert lab.split()[1]["errors"] == {}


def test_a_locked_store_times_out_instead_of_hanging(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab.sql("CREATE TABLE m (b TEXT)")
    monkeypatch.setattr(sqlite_export, "BACKUP_DEADLINE_S", 0.2)
    lock = sqlite3.connect(lab.db, isolation_level=None)
    lock.execute("BEGIN EXCLUSIVE")
    try:
        assert lab.split()[1]["errors"] == {"TimeoutError": 1}
    finally:
        lock.close()


def test_an_unreadable_records_directory_is_reported(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    def denied(path: object) -> list[str]:
        raise PermissionError

    monkeypatch.setattr(split_module.os, "listdir", denied)
    assert lab.split()[1]["errors"] == {"PermissionError": 1}


def test_linked_session_files_are_read_only_from_allowed_folders(lab: Lab) -> None:
    temporary = lab.tmp / "temporary"
    temporary.mkdir()
    (temporary / "kept.jsonl").write_text('{"n":1}\n')
    private = lab.tmp / "private.jsonl"
    private.write_text('{"secret":1}\n')
    (lab.logs / "kept.jsonl").symlink_to(temporary / "kept.jsonl")
    (lab.logs / "outside.jsonl").symlink_to(private)
    (lab.logs / "gone.jsonl").symlink_to(temporary / "gone.jsonl")
    (lab.logs / "sub").mkdir()
    (lab.logs / "again").symlink_to(lab.logs / "sub")  # a link inside the root hides nothing
    lab.sources = [Source("pi", "jsonl", lab.logs, "**/*.jsonl", (temporary,))]
    out, summary = lab.split()
    assert [(e["path"], d) for e, d in _payloads(out, "raw")] == [("kept.jsonl", b'{"n":1}\n')]
    assert summary["errors"] == {"linked_file_not_followed": 1}
    assert summary["broken_links"] == 1
    confirm(lab.state, out)

    (temporary / "kept.jsonl").unlink()  # macOS emptied the folder: what was sent stays sent
    out, summary = lab.split()
    assert summary["raw"] == 0 and summary["broken_links"] == 2


def test_the_default_pi_store_keeps_following_when_listed_in_a_config(tmp_path: Path) -> None:
    [pi] = [s for s in load_sources(None) if s.name == "pi"]
    config = tmp_path / "sources.json"
    config.write_text(json.dumps([{"name": "pi", "kind": "jsonl", "root": str(pi.root)}]))
    [again] = [s for s in load_sources(config) if s.name == "pi"]
    assert again.follow == pi.follow != ()


@pytest.mark.parametrize("follow", ["/tmp", ["relative"], [1]])
def test_follow_must_be_a_list_of_absolute_folders(tmp_path: Path, follow: object) -> None:
    config = tmp_path / "sources.json"
    entry = {"name": "pi", "kind": "jsonl", "root": str(tmp_path), "follow": follow}
    config.write_text(json.dumps([entry]))
    with pytest.raises(ValueError, match="list of absolute"):
        load_sources(config)


def test_a_target_that_cannot_be_read_is_not_called_broken(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    (lab.logs / "locked.jsonl").symlink_to(lab.tmp / "locked.jsonl")
    real = Path.resolve

    def resolve(path: Path, strict: bool = False) -> Path:
        if strict and path.name == "locked.jsonl":
            raise PermissionError
        return real(path, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve)
    lab.sources = [Source("claude", "jsonl", lab.logs, "**/*.jsonl")]
    summary = lab.split()[1]
    assert summary["errors"] == {"linked_file_not_followed": 1} and summary["broken_links"] == 0
