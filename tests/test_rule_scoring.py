"""Tests for rule_scores/1 scoring and immutable fixed security rule enforcement."""

from __future__ import annotations

import json
from pathlib import Path

from tempo_data.rule_scoring import score_rules


def test_security_rules_never_downgrade_under_100pct_false_blocks(tmp_path: Path) -> None:
    catalog = {
        "schema_version": "feature_catalog/1",
        "derived_prefixes": {},
        "informational": [],
        "features": [
            {
                "id": "secret_argv",
                "group": "safety",
                "rule_ids": ["HG-SECRET-ARGV"],
                "toggleable": False,
            },
            {
                "id": "style_nit",
                "group": "hygiene",
                "rule_ids": ["HG-NO-SLEEP-POLL"],
                "toggleable": True,
            },
        ],
    }
    cat_path = tmp_path / "catalog.json"
    cat_path.write_text(json.dumps(catalog), encoding="utf-8")

    events_dir = tmp_path / ".storage" / "harness"
    events_dir.mkdir(parents=True)
    lines = []
    for i in range(6):
        lines.append(
            json.dumps(
                {
                    "timestamp_utc": f"2026-12-28T12:00:0{i}Z",
                    "rule_id": "HG-SECRET-ARGV",
                    "decision": "deny",
                    "host": "cli",
                    "repo_root": "/repo/demo",
                }
            )
        )
        lines.append(
            json.dumps(
                {
                    "timestamp_utc": f"2026-12-28T12:01:0{i}Z",
                    "rule_id": "HG-NO-SLEEP-POLL",
                    "decision": "deny",
                    "host": "cli",
                    "repo_root": "/repo/demo",
                }
            )
        )
    (events_dir / "hook_events.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    payload = score_rules(
        tmp_path,
        catalog_path=cat_path,
        false_blocks_by_rule={"HG-SECRET-ARGV": 6, "HG-NO-SLEEP-POLL": 6},
        min_fires=5,
        downgrade_precision_threshold=0.5,
    )
    assert payload["schema_version"] == "rule_scores/1"
    by_id = {r["rule_id"]: r for r in payload["rules"]}

    sec = by_id["HG-SECRET-ARGV"]
    assert sec["security_fixed"] is True
    assert sec["recommendation"] == "keep_block"
    assert sec["precision"] == 0.0

    noisy = by_id["HG-NO-SLEEP-POLL"]
    assert noisy["security_fixed"] is False
    assert noisy["recommendation"] == "downgrade_to_warn"
