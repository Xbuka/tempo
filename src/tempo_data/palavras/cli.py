"""``tempo-palavras``: train the Decision Ladder from Gold, or route one task."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from tempo_data.palavras.knowledge import (
    DEFAULT_TTL_DAYS,
    PackError,
    build_pack,
    verify_pack,
    write_pack,
)
from tempo_data.palavras.router import load_model, load_sessions, route, train

DEFAULT_GOLD = Path(".storage/medallion/gold")
DEFAULT_PACKS = Path(".storage/knowledge_packs")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tempo-palavras")
    sub = parser.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("train")
    t.add_argument("--signals", type=Path, default=DEFAULT_GOLD / "labeled_sessions.parquet")
    t.add_argument("--out", type=Path, default=DEFAULT_GOLD / "palavras_model.json")
    r = sub.add_parser("route")
    r.add_argument("--model", type=Path, default=DEFAULT_GOLD / "palavras_model.json")
    r.add_argument("--repo", required=True)
    r.add_argument("--task-id", required=True)
    r.add_argument("--title", required=True)
    r.add_argument("--prompt", default="")
    r.add_argument("--directory", default="")
    r.add_argument("--traceparent")
    k = sub.add_parser("pack")
    k.add_argument("--repo-root", type=Path, default=Path("."))
    k.add_argument("--repo", required=True)
    k.add_argument("--scope", choices=("global", "repo", "slice"), default="repo")
    k.add_argument("--slice-id")
    k.add_argument("--ttl-days", type=int, default=DEFAULT_TTL_DAYS)
    k.add_argument("--out", type=Path, default=DEFAULT_PACKS)
    v = sub.add_parser("verify-pack")
    v.add_argument("pack", type=Path)
    v.add_argument("--repo-root", type=Path, default=Path("."))
    args = parser.parse_args(argv)
    if args.cmd in ("pack", "verify-pack"):
        try:
            if args.cmd == "pack":
                pack = build_pack(
                    args.repo_root,
                    args.repo,
                    args.scope,
                    slice_id=args.slice_id,
                    ttl_days=args.ttl_days,
                )
                print(write_pack(pack, args.out))
            else:
                verify_pack(json.loads(args.pack.read_text(encoding="utf-8")), args.repo_root)
                print("OK knowledge pack")
        except (PackError, OSError, ValueError) as exc:
            print(f"knowledge pack refused: {exc}", file=sys.stderr)
            return 1
        return 0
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
