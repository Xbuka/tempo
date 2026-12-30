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
from tempo_data.saci.adapters.codex_review import CodexReviewAdapter
from tempo_data.saci.port import DecisionAdapterError, with_reserve

EXIT_PASS, EXIT_FAIL, EXIT_ERROR = 0, 1, 2
MAX_PER_ROUND = 5
RECOMMENDATION = re.compile(
    r"Recommendation:\s*(?:\*\*(yes|no|[A-Z])\*\*|(yes|no|[A-Z])(?=\s*$|[.,;:]))"
)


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
    """Open questions in the `## Questions` sections (lago LAG-STD-002), None if unreadable.

    Same rules as `quilombo/scripts/planner_answers.ts`.
    """
    sections: list[list[tuple[int, list[str]]]] = []
    block: list[str] | None = None
    in_section, fence, readable = False, "", True
    for line in text.splitlines():
        mark = re.match(r"\s*(`{3,}|~{3,})(.*)$", line)
        if mark and mark[1][0] == "`" and "`" in mark[2]:
            mark = None  # inline code, not a fence
        code = bool(fence or mark)
        if mark:
            if not fence:
                fence = mark[1]
            elif mark[1][0] == fence[0] and len(mark[1]) >= len(fence) and not mark[2].strip():
                fence = ""
        if code:
            continue
        if line.startswith(("# ", "## ")):
            block = None
            in_section = bool(re.match(r"## Questions\b", line))
            if in_section:
                sections.append([])
        elif in_section and line.startswith("### "):
            heading = re.match(r"### Q(\d+)\.", line)
            block = [] if heading else None
            if heading:
                sections[-1].append((int(heading[1]), block))
            else:
                readable = False
        elif block is not None:
            block.append(line)
    questions = [question for section in sections for question in section]
    if fence or len({n for n, _ in questions}) != len(questions):
        readable = False
    if any(not 0 < len(section) <= MAX_PER_ROUND for section in sections):
        readable = False
    statuses = [_status(lines) for _, lines in questions]
    return statuses.count("open") if readable and None not in statuses else None


def _status(lines: list[str]) -> str | None:
    """Status of one question block, None when the block breaks a rule."""
    found = [line for line in lines if line.startswith("Status:")]
    match = (
        re.match(r"Status:\s*(open|answered|replaced)\s*$", found[0]) if len(found) == 1 else None
    )
    if match is None:
        return None
    if match[1] == "answered" and not any(re.match(r"Answer:\s*\S", line) for line in lines):
        return None
    recommendations = [line for line in lines if line.startswith("Recommendation:")]
    if len(recommendations) > 1:
        return None
    if match[1] == "open":
        found_line = RECOMMENDATION.match(recommendations[0]) if recommendations else None
        choice = (found_line[1] or found_line[2]) if found_line else None
        options = [option[1] for line in lines if (option := re.match(r"- ([A-Z]):", line))]
        if choice is None or (len(choice) == 1 and choice not in options):
            return None
    return match[1]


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


def judge(
    root: Path,
    rubric: dict[str, Any],
    adapter: AgyReviewAdapter,
    reserve: AgyReviewAdapter | None = None,
) -> tuple[int, list[str]]:
    files = sorted(p for p in root.rglob("*") if p.is_file())
    if not files:
        return EXIT_ERROR, ["No proposal text was received, so nothing was approved.", ""]
    code, lines = EXIT_PASS, []
    for path in files:
        name = path.relative_to(root).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
            review, used = with_reserve(adapter, reserve, lambda a, t=text: a.review(t, rubric))
        except (DecisionAdapterError, OSError, UnicodeDecodeError) as exc:
            lines += [f"### `{name}`: ERROR", "", f"The judge could not decide: {exc}", ""]
            code = EXIT_ERROR
            continue
        lines += render(name, review)
        if used is not adapter:
            lines += [f"`{adapter.provider}` gave no answer, so `{used.provider}` judged this.", ""]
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
    parser.add_argument(
        "--fallback", choices=("none", "codex"), default="none", help="engine when agy cannot run"
    )
    parser.add_argument("--codex-bin", default="codex", help="path to the Codex CLI")
    args = parser.parse_args(argv)
    try:
        rubric = load_rubric(args.rubric)
    except EvalError as exc:
        print(f"tempo-judge-proposal: {exc}", file=sys.stderr)
        return EXIT_ERROR
    adapter = AgyReviewAdapter(model=args.model, binary=args.agy_bin)
    reserve = CodexReviewAdapter(binary=args.codex_bin) if args.fallback == "codex" else None
    code, lines = judge(args.proposals, rubric, adapter, reserve)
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
