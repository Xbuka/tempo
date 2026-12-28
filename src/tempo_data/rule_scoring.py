"""Guardrail rule scorer emitting schema-validated ``rule_scores/1`` payloads."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import jsonschema

from tempo_data.feature_usage import collect_usage
from tempo_data.verify_common import load_schema

_SECURITY_MARKERS = (
    "SECRET",
    "BRONZE",
    "TAINT",
    "SUPPLY",
    "UNSAFE",
    "EVAL",
    "TAMPERED",
    "SANDBOX",
    "CONFIG-INVALID",
    "CORRUPT-STATE",
    "INVALID-STRUCT",
    "DOCS-CONFIG",
    "PACK-INVALID",
)


def is_security_fixed_rule(rule_id: str, catalog_entry: dict[str, Any] | None) -> bool:
    """Global Intent Invariant #5: security rules are strictly immutable."""
    upper = rule_id.upper()
    if any(marker in upper for marker in _SECURITY_MARKERS):
        return True
    if catalog_entry is not None:
        if str(catalog_entry.get("group", "")).lower() == "safety":
            return True
        if catalog_entry.get("toggleable") is False:
            return True
    return False


def _load_catalog_index(catalog_path: Path | None) -> dict[str, dict[str, Any]]:
    if catalog_path is None or not catalog_path.is_file():
        return {}
    raw = json.loads(catalog_path.read_text(encoding="utf-8"))
    index: dict[str, dict[str, Any]] = {}
    for feat in raw.get("features", []):
        for rid in feat.get("rule_ids", []):
            index[str(rid)] = feat
    return index


def _load_gold_run_stats(gold_path: Path | None) -> tuple[int, float]:
    if gold_path is None or not gold_path.is_file():
        return 0, 0.0
    with duckdb.connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(usd), 0.0) FROM read_parquet(?)",
            [str(gold_path)],
        ).fetchone()
    return int(row[0] or 0), float(row[1] or 0.0)


def score_rules(
    repo: Path,
    *,
    catalog_path: Path | None = None,
    events: list[Path] | None = None,
    gold_run_records: Path | None = None,
    false_blocks_by_rule: dict[str, int] | None = None,
    window_days: int = 30,
    min_fires: int = 5,
    downgrade_precision_threshold: float = 0.5,
) -> dict[str, Any]:
    """Join hook events, feature catalog, and Gold cost into validated ``rule_scores/1``."""
    resolved_catalog = catalog_path or (
        repo / "crates" / "hkit-core" / "src" / "feature_catalog.json"
    )
    cat_index = _load_catalog_index(resolved_catalog)
    source_run_records, total_usd = _load_gold_run_stats(gold_run_records)

    rules_data: dict[str, dict[str, Any]] = {}
    total_events = 0
    if resolved_catalog.is_file():
        usage = collect_usage(repo, events=events, catalog=resolved_catalog)
        rules_data = usage.get("rules", {})
        total_events = int(usage.get("totals", {}).get("cleaned", 0))

    fb_map = false_blocks_by_rule or {}
    all_rule_ids = sorted(set(rules_data) | set(fb_map))
    total_fires = sum(
        int(rules_data.get(rid, {}).get("deny", 0)) + int(rules_data.get(rid, {}).get("warn", 0))
        for rid in all_rule_ids
    )

    entries: list[dict[str, Any]] = []
    for rid in all_rule_ids:
        agg = rules_data.get(rid, {})
        cat_entry = cat_index.get(rid)
        fires = int(agg.get("deny", 0)) + int(agg.get("warn", 0))
        false_blocks = min(fires, max(0, int(fb_map.get(rid, 0)))) if fires > 0 else 0
        precision = round((fires - false_blocks) / fires, 4) if fires > 0 else None
        token_cost_usd = (
            round(total_usd * (fires / total_fires), 6)
            if total_fires > 0 and total_usd > 0
            else 0.0
        )
        sec_fixed = is_security_fixed_rule(rid, cat_entry)
        if sec_fixed:
            recommendation = "keep_block"
            rationale = "Fixed security rule (immutable per Global Intent Invariant #5)"
        elif fires < min_fires:
            recommendation = "insufficient_data"
            rationale = f"Fewer than {min_fires} observed fires in window"
        elif precision is not None and precision < downgrade_precision_threshold:
            recommendation = "downgrade_to_warn"
            rationale = f"Precision {precision} below threshold {downgrade_precision_threshold}"
        elif precision is not None and precision < 0.8:
            recommendation = "review_noisy"
            rationale = f"Moderate false-block friction (precision {precision})"
        else:
            recommendation = "keep_block"
            rationale = "Healthy rule precision"

        entry: dict[str, Any] = {
            "rule_id": rid.replace(":", "_"),
            "fires": fires,
            "false_blocks": false_blocks,
            "precision": precision,
            "token_cost_usd": token_cost_usd,
            "recommendation": recommendation,
            "security_fixed": sec_fixed,
            "rationale": rationale,
        }
        if agg.get("feature"):
            entry["feature"] = str(agg["feature"])
        if agg.get("group"):
            entry["group"] = str(agg["group"])
        entries.append(entry)

    payload: dict[str, Any] = {
        "schema_version": "rule_scores/1",
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "repo": repo.resolve().name,
        "window_days": window_days,
        "total_events": total_events,
        "source_run_records": source_run_records,
        "rules": entries,
    }
    jsonschema.Draft202012Validator(load_schema("rule_scores.schema.json")).validate(payload)
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tempo-rule-scores")
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--catalog", type=Path, default=None)
    parser.add_argument("--events", type=Path, nargs="*", default=None)
    parser.add_argument("--gold-run-records", type=Path, default=None)
    parser.add_argument(
        "--out", type=Path, default=Path(".storage/medallion/gold/rule_scores.json")
    )
    args = parser.parse_args(argv)
    payload = score_rules(
        args.repo,
        catalog_path=args.catalog,
        events=args.events,
        gold_run_records=args.gold_run_records,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
