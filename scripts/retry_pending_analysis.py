"""Offline preview by default. Explicitly confirm a specific task/result revision to analyze."""
import argparse
import asyncio
import hmac
import json
from pathlib import Path
import sys

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.services.pending_analysis import execute, preview


def ids(value):
    try:
        bounds = [int(n) for n in value.split("-")]
        if len(bounds) in (1, 2) and 0 < bounds[0] <= bounds[-1] < bounds[0] + 50:
            return tuple(range(bounds[0], bounds[-1] + 1))
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("Use one result ID or a range of at most 50 IDs.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task-id", required=True, type=int)
    parser.add_argument("--ids", type=ids, default=(), help="Result IDs, e.g. 100-110")
    parser.add_argument("--legacy", action="store_true", help="Explicit IDs of pre-queue AI errors only")
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--apply", metavar="PREVIEW_REVISION", help="Run inference. No notification is sent.")
    args = parser.parse_args()
    if Path.cwd().resolve() != ROOT:
        parser.error("Run from the project root")
    if args.legacy and not args.ids:
        parser.error("--legacy requires --ids")
    load_dotenv(ROOT / ".env")
    try:
        plan = preview(args.task_id, ids=args.ids, legacy=args.legacy, limit=args.limit)
        if not args.apply:
            print(json.dumps({"dry_run": True, "task_id": args.task_id,
                              "config_version": plan.binding["config_version"],
                              "ids": list(plan.rows), "revision": plan.revision,
                              "provider": plan.target[0], "model": plan.target[1], "ready": plan.ready,
                              "legacy": plan.legacy}))
            return 0
        if not plan.ready:
            parser.error("Enable and verify the ChatGPT provider before applying.")
        if not plan.rows or not hmac.compare_digest(args.apply, plan.revision):
            parser.error("Selection changed or empty. Preview again.")
        stats = asyncio.run(execute(plan))
        print(json.dumps(stats))
        return int(bool(stats["busy"] or stats["failed"]))
    except Exception:
        parser.error("Cannot verify the current task, prompts or stored items. No further requests sent.")


if __name__ == "__main__":
    sys.exit(main())
