"""Guards for the self-hosted Medallion workflow in a public repository (TEM-S-013)."""

from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/mac-medallion.yml"


def _load() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def test_only_schedule_and_manual_triggers() -> None:
    # PyYAML reads the bare key ``on`` as boolean True.
    assert set(_load()[True]) == {"schedule", "workflow_dispatch"}


def test_job_is_gated_to_main_and_opt_in() -> None:
    condition = _load()["jobs"]["medallion"]["if"]
    assert "github.ref == 'refs/heads/main'" in condition
    assert "vars.MAC_MEDALLION_ENABLED == 'true'" in condition


def test_only_the_aggregate_summary_is_uploaded() -> None:
    steps = _load()["jobs"]["medallion"]["steps"]
    uploads = [s["with"]["path"] for s in steps if "upload-artifact" in s.get("uses", "")]
    assert uploads == ["conservation_summary.json"]
