"""``tempo-palavras``: train the Decision Ladder from Gold, or route one task."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from tempo_data.palavras.router import load_model, load_sessions, route, train

DEFAULT_GOLD = Path(".storage/medallion/gold")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tempo-palavras")
    sub = parser.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("train")
    t.add_argument("--signals", type=Path, default=DEFAULT_GOLD / "session_signals.parquet")
    t.add_argument("--out", type=Path, default=DEFAULT_GOLD / "palavras_model.json")
    r = sub.add_parser("route")
    r.add_argument("--model", type=Path, default=DEFAULT_GOLD / "palavras_model.json")
    r.add_argument("--repo", required=True)
    r.add_argument("--task-id", required=True)
    r.add_argument("--title", required=True)
    r.add_argument("--prompt", default="")
    r.add_argument("--directory", default="")
    r.add_argument("--traceparent")
    args = parser.parse_args(argv)
    if args.cmd == "train":
        model = train(load_sessions(args.signals))
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(model, indent=2) + "\n", encoding="utf-8")
        report = {k: model[k] for k in ("classifier_version", "threshold", "split", "evaluation")}
        print(json.dumps({**report, "tier_counts": model["tier_counts"]}, indent=2))
        return 0
    decision = route(
        load_model(args.model),
        repo=args.repo,
        task_id=args.task_id,
        title=args.title,
        prompt=args.prompt,
        directory=args.directory,
        traceparent=args.traceparent,
    )
    print(json.dumps(decision, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
