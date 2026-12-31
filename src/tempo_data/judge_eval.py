"""Judge evals: measure a judge against a gold set before it may gate anything.

A judge without a gold set is an opinion with a cost. This module loads a rubric
(dimensions as data), a gold set (hand-labelled cases), predicts each case with
the rubric's deterministic checks and/or an external predictor command, and
reports per-dimension agreement. Fail-closed: no cases, unknown dimension or a
missing prediction is an input error (exit 2); agreement below the dimension
threshold is a verdict FAIL (exit 1).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import jsonschema

from tempo_data.saci.port import sanitize_input
from tempo_data.verify_common import load_schema

RUBRIC_SCHEMA = "judge_rubric.schema.json"
REPORT_SCHEMA = "judge_eval.schema.json"
CALIBRATION_SCHEMA = "judge_calibration.schema.json"
BINARY_LABELS = ["pass", "fail"]
PREDICTOR_TIMEOUT = 120
MAX_CASES = 500
EXIT_PASS, EXIT_FAIL, EXIT_INPUT = 0, 1, 2


class EvalError(Exception):
    """Invalid rubric, gold set, or prediction (fail-closed input error)."""


# --- deterministic checks (named, no shell, no network) ---------------------


def _check_max_lines(root: Path, params: dict[str, Any]) -> str:
    """Count raw lines of the single file in ``params['file']`` against a limit."""
    target, limit = _target(root, params), _int_param(params, "limit")
    lines = target.read_text(encoding="utf-8", errors="replace").count("\n")
    return "pass" if lines <= limit else "fail"


def _check_forbidden_regex(root: Path, params: dict[str, Any]) -> str:
    """Fail when ``params['pattern']`` matches the case file."""
    text = _target(root, params).read_text(encoding="utf-8", errors="replace")
    if not re.search(str(params["pattern"]), text):
        return "pass"
    return "fail"


def _check_required_regex(root: Path, params: dict[str, Any]) -> str:
    """Pass only when ``params['pattern']`` matches the case file."""
    text = _target(root, params).read_text(encoding="utf-8", errors="replace")
    return "pass" if re.search(str(params["pattern"]), text) else "fail"


CHECKS: dict[str, Callable[[Path, dict[str, Any]], str]] = {
    "max_lines": _check_max_lines,
    "forbidden_regex": _check_forbidden_regex,
    "required_regex": _check_required_regex,
}


def _int_param(params: dict[str, Any], key: str) -> int:
    value = params.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise EvalError(f"check param {key!r} must be an integer")
    return value


def _target(root: Path, params: dict[str, Any]) -> Path:
    """Resolve ``params['file']`` inside ``root`` and refuse path traversal."""
    name = params.get("file", "artifact")
    if not isinstance(name, str) or not name:
        raise EvalError("check param 'file' must be a non-empty string")
    path = (root / name).resolve()
    if root.resolve() not in path.parents or not path.is_file():
        raise EvalError(f"case file not found inside case root: {name}")
    return path


# --- rubric and gold loading -------------------------------------------------


def load_rubric(path: Path) -> dict[str, Any]:
    """Load and validate a rubric; deterministic dimensions use pass/fail only."""
    try:
        rubric = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise EvalError(f"cannot read rubric {path}: {exc}") from exc
    try:
        jsonschema.Draft202012Validator(load_schema(RUBRIC_SCHEMA)).validate(rubric)
    except jsonschema.ValidationError as exc:
        where = ".".join(str(p) for p in exc.absolute_path) or "<root>"
        raise EvalError(f"invalid rubric at {where}: {exc.message}") from exc
    seen: set[str] = set()
    for dim in rubric["dimensions"]:
        if dim["id"] in seen:
            raise EvalError(f"duplicate dimension id: {dim['id']}")
        seen.add(dim["id"])
        if dim["kind"] == "deterministic":
            if dim["labels"] != BINARY_LABELS:
                raise EvalError(f"dimension {dim['id']}: deterministic labels must be pass/fail")
            if dim["check"] not in CHECKS:
                raise EvalError(f"dimension {dim['id']}: unknown check {dim['check']!r}")
    return rubric


def rubric_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def load_gold(path: Path, rubric: dict[str, Any]) -> list[dict[str, Any]]:
    """Load the JSONL gold set and check every case covers every dimension."""
    dims = {dim["id"]: dim for dim in rubric["dimensions"]}
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise EvalError(f"cannot read gold set {path}: {exc}") from exc
    cases: list[dict[str, Any]] = []
    ids: set[str] = set()
    for lineno, line in enumerate(raw.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            case = json.loads(line)
        except ValueError as exc:
            raise EvalError(f"gold line {lineno}: invalid JSON: {exc}") from exc
        case_id = case.get("case_id")
        if not isinstance(case_id, str) or not case_id:
            raise EvalError(f"gold line {lineno}: missing case_id")
        if case_id in ids:
            raise EvalError(f"gold line {lineno}: duplicate case_id {case_id}")
        ids.add(case_id)
        expected = case.get("expected")
        if not isinstance(expected, dict):
            raise EvalError(f"gold case {case_id}: 'expected' must be an object")
        if set(expected) != set(dims):
            raise EvalError(f"gold case {case_id}: expected labels must cover every dimension")
        for dim_id, label in expected.items():
            if label not in dims[dim_id]["labels"]:
                raise EvalError(f"gold case {case_id}: label {label!r} not in {dim_id}")
        root = case.get("root")
        if not isinstance(root, str) or not root:
            raise EvalError(f"gold case {case_id}: missing root directory")
        cases.append(
            {
                "case_id": case_id,
                "root": (path.parent / root).resolve(),
                "expected": expected,
            }
        )
    if not cases:
        raise EvalError("gold set has zero cases (fail-closed)")
    if len(cases) > MAX_CASES:
        raise EvalError(f"gold set exceeds {MAX_CASES} cases")
    return cases


# --- prediction ---------------------------------------------------------------


def _command_predictor(cmd: str, dims: list[str]) -> Callable[[dict[str, Any]], dict[str, str]]:
    """Run an external predictor once per case; it prints {dim: label} JSON."""

    def predict(case: dict[str, Any]) -> dict[str, str]:
        try:
            done = subprocess.run(
                cmd,
                shell=True,
                cwd=case["root"],
                capture_output=True,
                text=True,
                check=False,
                timeout=PREDICTOR_TIMEOUT,
            )
            payload = json.loads(done.stdout)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise EvalError(f"predictor failed on {case['case_id']}: {exc}") from exc
        if not isinstance(payload, dict):
            raise EvalError(f"predictor output for {case['case_id']} must be an object")
        missing = [dim for dim in dims if dim not in payload]
        if missing:
            raise EvalError(f"predictor missing dimensions on {case['case_id']}: {missing}")
        return {dim: str(payload[dim]) for dim in dims}

    return predict


def predict_case(
    case: dict[str, Any],
    rubric: dict[str, Any],
    command_predictor: Callable[[dict[str, Any]], dict[str, str]] | None,
) -> dict[str, str]:
    """Predict one case: deterministic checks run here, model dims use the command."""
    out: dict[str, str] = {}
    for dim in rubric["dimensions"]:
        if dim["kind"] == "deterministic":
            try:
                out[dim["id"]] = CHECKS[dim["check"]](case["root"], dim.get("params") or {})
            except EvalError:
                raise
            except (OSError, re.error) as exc:
                raise EvalError(f"check {dim['check']} failed on {case['case_id']}: {exc}") from exc
        else:
            if command_predictor is None:
                raise EvalError(
                    f"dimension {dim['id']} is kind=model; pass --predictor-cmd to evaluate it"
                )
            out[dim["id"]] = command_predictor(case)[dim["id"]]
        if out[dim["id"]] not in dim["labels"]:
            raise EvalError(
                f"case {case['case_id']} dimension {dim['id']}: "
                f"prediction {out[dim['id']]!r} not in {dim['labels']}"
            )
    return out


# --- metrics ------------------------------------------------------------------


def _kappa(pairs: list[tuple[str, str]]) -> float | None:
    """Cohen's kappa over binary pass/fail labels; None for non-binary dimensions."""
    labels = {label for pair in pairs for label in pair}
    if not labels <= set(BINARY_LABELS):
        return None
    n = len(pairs)
    observed = sum(1 for expected, got in pairs if expected == got) / n
    exp_pass = sum(1 for expected, _ in pairs if expected == "pass") / n
    got_pass = sum(1 for _, got in pairs if got == "pass") / n
    expected_agree = exp_pass * got_pass + (1 - exp_pass) * (1 - got_pass)
    if expected_agree >= 1.0:
        return 1.0 if observed == 1.0 else 0.0
    return round((observed - expected_agree) / (1 - expected_agree), 4)


def _dimension_report(dim: dict[str, Any], predictions: list[tuple[str, str]]) -> dict[str, Any]:
    total = len(predictions)
    exact = sum(1 for expected, got in predictions if expected == got)
    accuracy = round(exact / total, 4)
    binary = set(dim["labels"]) == set(BINARY_LABELS)
    false_pass = sum(1 for expected, got in predictions if expected == "fail" and got == "pass")
    false_block = sum(1 for expected, got in predictions if expected == "pass" and got == "fail")
    status = "PASS" if accuracy >= float(dim["threshold"]) else "FAIL"
    return {
        "kind": dim["kind"],
        "cases": total,
        "accuracy": accuracy,
        "false_pass": false_pass if binary else 0,
        "false_block": false_block if binary else 0,
        "kappa": _kappa(predictions),
        "threshold": float(dim["threshold"]),
        "status": status,
    }


def evaluate(
    rubric: dict[str, Any],
    gold: list[dict[str, Any]],
    command_predictor: Callable[[dict[str, Any]], dict[str, str]] | None = None,
    *,
    show_misses: bool = False,
) -> dict[str, Any]:
    """Return a validated-shaped eval report; FAIL when any dimension misses its threshold."""
    per_dim: dict[str, list[tuple[str, str]]] = {dim["id"]: [] for dim in rubric["dimensions"]}
    for case in gold:
        predicted = predict_case(case, rubric, command_predictor)
        for dim in rubric["dimensions"]:
            expected, got = case["expected"][dim["id"]], predicted[dim["id"]]
            per_dim[dim["id"]].append((expected, got))
            if show_misses and expected != got:
                # The report holds totals only; on request, this says which case to read.
                miss = f"miss: {case['case_id']} {dim['id']} expected={expected} got={got}"
                # Gold ids can come from outside this repository: same redaction as judge input.
                print(sanitize_input(miss), file=sys.stderr)
    dimensions = {
        dim["id"]: _dimension_report(dim, per_dim[dim["id"]]) for dim in rubric["dimensions"]
    }
    failed = [dim_id for dim_id, report in dimensions.items() if report["status"] == "FAIL"]
    predictor: dict[str, Any] = {
        "kind": "command" if command_predictor else "deterministic",
    }
    if command_predictor:
        predictor["cmd"] = getattr(command_predictor, "cmd", "external")
    return {
        "schema_version": "judge_eval/1",
        "rubric_id": rubric["id"],
        "rubric_sha": "0" * 12,
        "predictor": predictor,
        "cases": len(gold),
        "verdict": "FAIL" if failed else "PASS",
        "failed_dimensions": failed,
        "dimensions": dimensions,
    }


def validate_report(report: dict[str, Any]) -> None:
    try:
        jsonschema.Draft202012Validator(load_schema(REPORT_SCHEMA)).validate(report)
    except jsonschema.ValidationError as exc:
        where = ".".join(str(p) for p in exc.absolute_path) or "<root>"
        raise EvalError(f"invalid judge eval report at {where}: {exc.message}") from exc


def build_calibration_report(
    eval_report: dict[str, Any],
    *,
    human_signed_off: bool = False,
    reviewer: str | None = None,
) -> dict[str, Any]:
    """Build and fail-closed validate a ``judge_calibration/1`` report from an eval report."""
    from datetime import UTC, datetime

    per_dim: dict[str, Any] = {}
    total_under = 0
    for dim_id, metrics in eval_report["dimensions"].items():
        under = int(metrics["false_pass"])
        over = int(metrics["false_block"])
        total_under += under
        per_dim[dim_id] = {
            "cases": int(metrics["cases"]),
            "agreement": float(metrics["accuracy"]),
            "under_classifications": under,
            "over_classifications": over,
            "kappa": metrics["kappa"],
            "kind": str(metrics["kind"]),
            "threshold": float(metrics["threshold"]),
            "status": str(metrics["status"]),
        }
    gating_eligible = (
        total_under == 0 and bool(human_signed_off) and eval_report["verdict"] == "PASS"
    )
    predictor: dict[str, Any] = {"kind": str(eval_report["predictor"]["kind"])}
    if "cmd" in eval_report["predictor"]:
        predictor["cmd"] = str(eval_report["predictor"]["cmd"])
    calibration: dict[str, Any] = {
        "schema_version": "judge_calibration/1",
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "rubric_id": str(eval_report["rubric_id"]),
        "rubric_sha": str(eval_report["rubric_sha"]),
        "case_count": int(eval_report["cases"]),
        "per_dimension_agreement": per_dim,
        "judge_under_classification": total_under,
        "gating_eligible": gating_eligible,
        "human_signed_off": bool(human_signed_off),
        "reviewer": reviewer,
        "verdict": str(eval_report["verdict"]),
        "predictor": predictor,
    }
    try:
        jsonschema.Draft202012Validator(load_schema(CALIBRATION_SCHEMA)).validate(calibration)
    except jsonschema.ValidationError as exc:
        where = ".".join(str(p) for p in exc.absolute_path) or "<root>"
        raise EvalError(f"invalid judge calibration report at {where}: {exc.message}") from exc
    return calibration


# --- CLI ----------------------------------------------------------------------


def render_gold_review_markdown(
    rubric_path: Path,
    gold_path: Path,
    *,
    eval_report: dict[str, Any] | None = None,
) -> str:
    """Render a single-page human-readable Markdown review sheet for an EC-2 gold set."""
    rubric = load_rubric(rubric_path)
    gold = load_gold(gold_path, rubric)
    sha = rubric_sha(rubric_path)
    dims = rubric["dimensions"]
    dim_ids = [str(d["id"]) for d in dims]

    pass_cases = sum(1 for c in gold if all(v == "pass" for v in c["expected"].values()))
    fail_cases = len(gold) - pass_cases

    lines: list[str] = [
        f"# `saci` Gold-Set Human Review — `{rubric['id']}` (`EC-2`)",
        "",
        "_Single-page audit view generated by `tempo-judge-eval --render-review`._",
        "",
        f"- **Rubric ID:** `{rubric['id']}`",
        f"- **Rubric SHA:** `{sha}`",
        f"- **Cases:** `{len(gold)}` (`PASS`: **{pass_cases}**, `FAIL`: **{fail_cases}**)",
        "",
        "## Dimensions",
        "",
        "| Dimension | Kind | Threshold | Meaning |",
        "| --- | --- | ---: | --- |",
    ]
    for d in dims:
        lines.append(f"| `{d['id']}` | `{d['kind']}` | `{d['threshold']}` | {d['description']} |")

    header_cols = " | ".join(d_id.capitalize() for d_id in dim_ids)
    header_sep = " | ".join("---:" if False else ":---:" for _ in dim_ids)
    lines.extend(
        [
            "",
            "## Cases (Review & Approve)",
            "",
            f"| # | Case ID | Expected | {header_cols} | Artifact Summary | Ok? |",
            f"| ---: | --- | :---: | {header_sep} | --- | :---: |",
        ]
    )
    for idx, case in enumerate(gold, start=1):
        exp = case["expected"]
        overall = "PASS" if all(exp[d] == "pass" for d in dim_ids) else "FAIL"
        badges = " | ".join("PASS" if exp[d] == "pass" else "FAIL" for d in dim_ids)
        art_path = case["root"] / "artifact.md"
        if not art_path.is_file():
            art_path = case["root"] / "artifact"
        summary = ""
        if art_path.is_file():
            body_lines = [
                ln.strip()
                for ln in art_path.read_text(encoding="utf-8", errors="replace").splitlines()
                if ln.strip() and not ln.strip().startswith("#")
            ]
            summary = " ".join(body_lines).replace("|", "\\|")
        lines.append(
            f"| {idx} | `{case['case_id']}` | **{overall}** | {badges} | {summary} | [ ] |"
        )

    if eval_report is not None:
        lines.extend(
            [
                "",
                "## Latest Eval Summary",
                "",
                f"- **Verdict:** `{eval_report['verdict']}`",
                f"- **Predictor:** `{eval_report['predictor']}`",
            ]
        )

    lines.extend(
        [
            "",
            "## Sign-Off (Closing `EC-2`)",
            "",
            "1. Confirm each expected label above (`PASS` = clean example, `FAIL` = known defect).",
            "2. Run a calibrated predictor via the pluggable DecisionPort "
            "(e.g. `gemini-decisions`, `jev`, `local-engine`, `command`, or `codex`):",
            "   ```bash",
            "   tempo-judge-eval --rubric evals/saci/rubric.json \\",
            "     --gold evals/saci/gold.jsonl \\",
            "     --provider gemini-decisions \\",
            "     --human-signed-off --reviewer <owner>",
            "   ```",
            "3. `judge.py` and `judge_cascade.py` stay strictly **advisory** until "
            "`judge_under_classification == 0` AND `human_signed_off == true`.",
            "4. A calibration holds only for the provider and model that judged the cases "
            "(`predictor` in the report).",
            "",
        ]
    )
    return "\n".join(lines)


def run_eval(
    rubric_path: Path,
    gold_path: Path,
    *,
    predictor_cmd: str | None = None,
    predictor_fn: Callable[[dict[str, Any]], dict[str, str]] | None = None,
    show_misses: bool = False,
) -> dict[str, Any]:
    """Load inputs, evaluate, and return the validated report."""
    rubric = load_rubric(rubric_path)
    gold = load_gold(gold_path, rubric)
    model_dims = [dim["id"] for dim in rubric["dimensions"] if dim["kind"] == "model"]
    predictor: Callable[[dict[str, Any]], dict[str, str]] | None = predictor_fn
    if predictor is None and predictor_cmd:
        predictor = _command_predictor(predictor_cmd, model_dims or [])
        predictor.cmd = predictor_cmd  # type: ignore[attr-defined]
    elif predictor is None and model_dims:
        raise EvalError(
            f"dimensions {model_dims} are kind=model; pass --provider or --predictor-cmd"
        )
    report = evaluate(rubric, gold, predictor, show_misses=show_misses)
    report["rubric_sha"] = rubric_sha(rubric_path)
    validate_report(report)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="hkit judge eval: measure a judge on a gold set")
    parser.add_argument("--rubric", type=Path, required=True, help="rubric.json path")
    parser.add_argument("--gold", type=Path, required=True, help="gold.jsonl path")
    parser.add_argument("--out", type=Path, help="report path (default .storage/judge)")
    parser.add_argument(
        "--calibration-out",
        type=Path,
        default=None,
        help="optional judge_calibration/1 output path",
    )
    parser.add_argument(
        "--human-signed-off",
        action="store_true",
        help="mark calibration report as human-reviewed (required for gating_eligible)",
    )
    parser.add_argument("--reviewer", default=None, help="optional reviewer identifier")
    parser.add_argument(
        "--show-misses",
        action="store_true",
        help="print each case and dimension the judge got wrong to stderr",
    )
    parser.add_argument("--predictor-cmd", default=None, help="external predictor for model dims")
    parser.add_argument(
        "--render-review",
        type=Path,
        default=None,
        help="render a single-page Markdown gold-set review sheet and exit",
    )
    parser.add_argument(
        "--provider",
        choices=("gemini-decisions", "jev", "local-engine", "command", "agy", "codex"),
        default=None,
        help="pluggable saci DecisionPort provider for model dims",
    )
    parser.add_argument(
        "--provider-model",
        default=None,
        help="optional model name override for --provider",
    )
    parser.add_argument(
        "--provider-endpoint",
        default=None,
        help="optional HTTP endpoint override for --provider",
    )
    args = parser.parse_args(argv)
    if args.render_review is not None:
        try:
            sheet = render_gold_review_markdown(args.rubric, args.gold)
        except EvalError as exc:
            print(f"tempo-judge-eval: {exc}", file=sys.stderr)
            return EXIT_INPUT
        args.render_review.parent.mkdir(parents=True, exist_ok=True)
        args.render_review.write_text(sheet, encoding="utf-8")
        print(f"wrote review sheet: {args.render_review}")
        return EXIT_PASS
    try:
        predictor_fn = None
        if args.provider:
            from tempo_data.saci import (
                DecisionAdapterError,
                adapter_to_predictor,
                build_decision_adapter,
            )

            rubric_obj = load_rubric(args.rubric)
            try:
                adapter = build_decision_adapter(
                    args.provider,
                    model=args.provider_model,
                    endpoint=args.provider_endpoint,
                    command=args.predictor_cmd,
                )
            except DecisionAdapterError as exc:
                raise EvalError(str(exc)) from exc
            predictor_fn = adapter_to_predictor(adapter, rubric_obj)
        report = run_eval(
            args.rubric,
            args.gold,
            predictor_cmd=args.predictor_cmd,
            predictor_fn=predictor_fn,
            show_misses=args.show_misses,
        )
        calibration = build_calibration_report(
            report,
            human_signed_off=args.human_signed_off,
            reviewer=args.reviewer,
        )
    except (EvalError, ValueError) as exc:
        print(f"tempo-judge-eval: {exc}", file=sys.stderr)
        return EXIT_INPUT
    target = args.out or Path(".storage/judge") / f"eval_{report['rubric_id']}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    cal_target = args.calibration_out or target.parent / f"calibration_{report['rubric_id']}.json"
    cal_target.parent.mkdir(parents=True, exist_ok=True)
    cal_target.write_text(json.dumps(calibration, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))
    failed = report["verdict"] != "PASS" or int(calibration["judge_under_classification"]) > 0
    return EXIT_FAIL if failed else EXIT_PASS


if __name__ == "__main__":
    raise SystemExit(main())
