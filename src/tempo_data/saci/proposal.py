"""Judge architecture proposals (ADRs and specs) and write a Markdown verdict.

Exit codes: 0 all pass, 1 a proposal was rejected, 2 the judge could not decide.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Any

from tempo_data.judge_eval import EvalError, load_rubric, rubric_sha
from tempo_data.saci.adapters.agy_review import AgyReviewAdapter, Review
from tempo_data.saci.port import DecisionAdapterError

EXIT_PASS, EXIT_FAIL, EXIT_ERROR = 0, 1, 2


def _clean(text: str) -> str:
    """One line, with no mentions, links, HTML or table breaks coming from model output."""
    flat = " ".join(text.split()).replace("\\", "\\\\")
    for old, new in (("@", "@\u200b"), ("<", "&lt;"), ("|", "\\|"), ("[", "\\["), ("]", "\\]")):
        flat = flat.replace(old, new)
    # A zero-width space keeps bare addresses from turning into links.
    return re.sub(r"(?i)\bwww\.", "www\u200b.", flat.replace("://", ":\u200b//"))


def _span(text: str) -> str:
    """One line for a code span, where Markdown escapes would show as written."""
    return " ".join(text.split()).replace("`", "")


def open_questions(text: str) -> int | None:
    """Open questions in the `## Questions` sections (lago LAG-STD-002), None if unreadable."""
    sections: list[list[str | None]] = []
    current: list[str | None] | None = None
    fenced, readable = False, True
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
        if fenced:
            continue
        if line.startswith("## "):
            current = None
            if re.match(r"## Questions\b", line):
                current = []
                sections.append(current)
        elif current is None:
            continue
        elif line.startswith("### "):
            readable &= bool(re.match(r"### Q\d+\.", line))
            current.append(None)
        elif current and line.startswith("Status:"):
            current[-1] = line.removeprefix("Status:").strip()
    statuses = [status for section in sections for status in section]
    if not all(sections) or any(s not in ("open", "answered") for s in statuses):
        readable = False
    return statuses.count("open") if readable else None


def render_questions(text: str) -> list[str]:
    """Advisory line: it never changes pass or fail."""
    count = open_questions(text)
    shown = "unreadable question block" if count is None else str(count)
    return [f"Open questions: {shown}.", ""]


def render(name: str, review: Review) -> list[str]:
    lines = [
        f"### `{name}`: {'PASS' if review.passed else 'FAIL'}",
        "",
        "| Dimension | Verdict | Reason |",
        "| --- | --- | --- |",
    ]
    for dim, label in review.labels.items():
        lines.append(f"| {dim} | {label} | {_clean(review.reasons.get(dim, ''))} |")
    lines.append("")
    if review.critical_points:
        lines.append("**Critical points**")
        lines.extend(f"- {_clean(point)}" for point in review.critical_points)
    else:
        lines.append("No critical points.")
    lines.append("")
    return lines


def render_rubric(rubric: dict[str, Any]) -> list[str]:
    """The criteria the verdict was judged against, folded away."""
    lines = [
        "<details><summary>Rubric used</summary>",
        "",
        "| Dimension | Pass when | Fail when |",
        "| --- | --- | --- |",
    ]
    for dim in rubric.get("dimensions", []):
        criteria = (dim.get("params") or {}).get("criteria") or {}
        passes = _clean(str(criteria.get("true") or dim.get("description") or ""))
        lines.append(f"| {dim['id']} | {passes} | {_clean(str(criteria.get('false') or ''))} |")
    return [*lines, "", "</details>", ""]


def judge(root: Path, rubric: dict[str, Any], adapter: AgyReviewAdapter) -> tuple[int, list[str]]:
    files = sorted(p for p in root.rglob("*") if p.is_file())
    if not files:
        return EXIT_ERROR, ["No proposal text was received, so nothing was approved.", ""]
    code, lines = EXIT_PASS, []
    for path in files:
        name = path.relative_to(root).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
            review = adapter.review(text, rubric)
        except (DecisionAdapterError, OSError, UnicodeDecodeError) as exc:
            lines += [f"### `{name}`: ERROR", "", f"The judge could not decide: {exc}", ""]
            code = EXIT_ERROR
            continue
        lines += render(name, review)
        if path.suffix == ".md":
            lines += render_questions(text)
        if not review.passed:
            code = max(code, EXIT_FAIL)
    return code, lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Judge architecture proposals with saci")
    parser.add_argument("--rubric", type=Path, required=True)
    parser.add_argument("--proposals", type=Path, required=True, help="directory of proposals")
    parser.add_argument("--out", type=Path, required=True, help="Markdown verdict path")
    parser.add_argument("--model", default=AgyReviewAdapter.DEFAULT_MODEL)
    parser.add_argument("--agy-bin", default="agy", help="path to the Antigravity CLI")
    args = parser.parse_args(argv)
    try:
        rubric = load_rubric(args.rubric)
    except EvalError as exc:
        print(f"tempo-judge-proposal: {exc}", file=sys.stderr)
        return EXIT_ERROR
    adapter = AgyReviewAdapter(model=args.model, binary=args.agy_bin)
    code, lines = judge(args.proposals, rubric, adapter)
    header = [
        "## Proposal judge",
        "",
        f"Rubric `{rubric.get('id', '?')}` (`{rubric_sha(args.rubric)}`), model `{args.model}`.",
        "",
    ]
    report = "\n".join(header + lines + render_rubric(rubric))
    args.out.write_text(report, encoding="utf-8")
    print(report)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
