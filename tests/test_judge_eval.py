"""Judge evals: rubric as data, gold-set agreement, fail-closed inputs."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tempo_data import judge_eval
from tempo_data.judge_eval import EvalError

_REPO_ROOT = Path(__file__).resolve().parents[1]
_RUBRIC_DIR = _REPO_ROOT / "evals" / "judge" / "artifact_discipline"


def test_seeded_gold_set_passes() -> None:
    report = judge_eval.run_eval(_RUBRIC_DIR / "rubric.json", _RUBRIC_DIR / "gold.jsonl")
    assert report["verdict"] == "PASS", report["failed_dimensions"]
    assert report["cases"] == 6
    assert report["predictor"] == {"kind": "deterministic"}
    assert len(report["rubric_sha"]) == 12
    for dim in report["dimensions"].values():
        assert dim["accuracy"] == 1.0
        assert dim["false_pass"] == 0
        assert dim["false_block"] == 0
        assert dim["kappa"] == 1.0


def _write_case(tmp_path: Path, body: str) -> Path:
    case = tmp_path / "case"
    case.mkdir()
    (case / "artifact").write_text(body, encoding="utf-8")
    return case


def _write_rubric(tmp_path: Path, pattern: str) -> Path:
    rubric = {
        "version": 1,
        "id": "probe",
        "dimensions": [
            {
                "id": "has_marker",
                "kind": "deterministic",
                "check": "required_regex",
                "params": {"file": "artifact", "pattern": pattern},
                "labels": ["pass", "fail"],
                "description": "Artifact mentions the marker.",
                "threshold": 1.0,
            }
        ],
    }
    path = tmp_path / "rubric.json"
    path.write_text(json.dumps(rubric), encoding="utf-8")
    return path


def test_false_pass_fails_the_verdict(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_case(tmp_path, "MARKER here\n")
    rubric_path = _write_rubric(tmp_path, "MARKER")
    gold = tmp_path / "gold.jsonl"
    gold.write_text(
        json.dumps({"case_id": "c1", "root": "case", "expected": {"has_marker": "fail"}}) + "\n",
        encoding="utf-8",
    )
    code = judge_eval.main(["--rubric", str(rubric_path), "--gold", str(gold), "--show-misses"])
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert code == judge_eval.EXIT_FAIL
    assert report["verdict"] == "FAIL"
    assert report["dimensions"]["has_marker"]["false_pass"] == 1
    assert captured.err == "miss: c1 has_marker expected=fail got=pass\n"


def test_shown_misses_are_redacted(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_case(tmp_path, "MARKER here\n")
    rubric_path = _write_rubric(tmp_path, "MARKER")
    gold = tmp_path / "gold.jsonl"
    case = {"case_id": "someone@example.com", "root": "case", "expected": {"has_marker": "fail"}}
    gold.write_text(json.dumps(case) + "\n", encoding="utf-8")
    judge_eval.main(["--rubric", str(rubric_path), "--gold", str(gold), "--show-misses"])
    err = capsys.readouterr().err
    assert "miss:" in err and "someone@example.com" not in err


def test_zero_cases_fails_closed(tmp_path: Path) -> None:
    _write_case(tmp_path, "x\n")
    rubric_path = _write_rubric(tmp_path, "MARKER")
    gold = tmp_path / "gold.jsonl"
    gold.write_text("", encoding="utf-8")
    with pytest.raises(EvalError, match="zero cases"):
        judge_eval.run_eval(rubric_path, gold)


def test_model_dimension_requires_predictor(tmp_path: Path) -> None:
    _write_case(tmp_path, "x\n")
    rubric = {
        "version": 1,
        "id": "model_probe",
        "dimensions": [
            {
                "id": "decision_quality",
                "kind": "model",
                "labels": ["pass", "fail"],
                "description": "Judge reads the decision note.",
                "threshold": 0.9,
            }
        ],
    }
    rubric_path = tmp_path / "rubric.json"
    rubric_path.write_text(json.dumps(rubric), encoding="utf-8")
    gold = tmp_path / "gold.jsonl"
    gold.write_text(
        json.dumps({"case_id": "c1", "root": "case", "expected": {"decision_quality": "pass"}})
        + "\n",
        encoding="utf-8",
    )
    with pytest.raises(EvalError, match="predictor-cmd"):
        judge_eval.run_eval(rubric_path, gold)
    report = judge_eval.run_eval(
        rubric_path,
        gold,
        predictor_cmd='python3 -c \'print("{\\"decision_quality\\": \\"pass\\"}")\'',
    )
    assert report["verdict"] == "PASS"
    assert report["predictor"]["kind"] == "command"


def test_saci_starter_gold_set_and_calibration_guard(tmp_path: Path) -> None:
    from tempo_data.judge import resolve_effective_enforcement

    saci_dir = _REPO_ROOT / "evals" / "saci"
    rubric = judge_eval.load_rubric(saci_dir / "rubric.json")
    gold = judge_eval.load_gold(saci_dir / "gold.jsonl", rubric)
    assert len(gold) >= 20
    # Zero local home paths inside saci evals.
    for path in saci_dir.rglob("*"):
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            assert "/Users/" not in text
            assert "/home/" not in text

    # Failing predictor produces under_classification > 0 and gating_eligible == False.
    fail_report = judge_eval.run_eval(
        saci_dir / "rubric.json",
        saci_dir / "gold.jsonl",
        predictor_cmd=(
            "python3 -c 'import json; print(json.dumps("
            '{"architecture":"pass","clarity":"pass","cohesion":"pass","tradeoffs":"pass","fail_closed":"pass"}))\''
        ),
    )
    cal_fail = judge_eval.build_calibration_report(fail_report, human_signed_off=False)
    assert cal_fail["judge_under_classification"] > 0
    assert cal_fail["gating_eligible"] is False

    cal_path = tmp_path / "calibration.json"
    cal_path.write_text(json.dumps(cal_fail), encoding="utf-8")
    eff, reason = resolve_effective_enforcement(
        "blocking",
        calibration_path=cal_path,
        expected_rubric_sha=cal_fail["rubric_sha"],
    )
    assert eff == "advisory"
    assert reason is not None

    # Valid unsigned report still forces advisory.
    perfect_report = dict(fail_report)
    perfect_report["verdict"] = "PASS"
    perfect_report["dimensions"] = {
        k: dict(v, accuracy=1.0, false_pass=0, false_block=0, kappa=1.0, status="PASS")
        for k, v in fail_report["dimensions"].items()
    }
    cal_unsigned = judge_eval.build_calibration_report(perfect_report, human_signed_off=False)
    assert cal_unsigned["judge_under_classification"] == 0
    assert cal_unsigned["gating_eligible"] is False
    cal_path.write_text(json.dumps(cal_unsigned), encoding="utf-8")
    eff, _ = resolve_effective_enforcement(
        "blocking",
        calibration_path=cal_path,
        expected_rubric_sha=cal_unsigned["rubric_sha"],
    )
    assert eff == "advisory"

    # Mismatched rubric_sha forces advisory even if signed off.
    cal_signed = judge_eval.build_calibration_report(
        perfect_report, human_signed_off=True, reviewer="owner"
    )
    assert cal_signed["gating_eligible"] is True
    cal_path.write_text(json.dumps(cal_signed), encoding="utf-8")
    eff, reason = resolve_effective_enforcement(
        "blocking",
        calibration_path=cal_path,
        expected_rubric_sha="000000000000",
    )
    assert eff == "advisory"
    assert "mismatch" in (reason or "")

    # Matching rubric_sha + under_classification == 0 + human_signed_off allows blocking.
    eff, reason = resolve_effective_enforcement(
        "blocking",
        calibration_path=cal_path,
        expected_rubric_sha=cal_signed["rubric_sha"],
    )
    assert eff == "blocking"
    assert reason is None
