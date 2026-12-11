"""Collect ``TRACE_METRICS`` lines from kit/eval logs into JSON + CSV.

The serve container writes one ``TRACE_METRICS <json>`` line to the evaluator
log per task (see ``core/telemetry.py``).  Those logs are the only durable
record of a dev-set run, so this script scans them offline and produces the
tables used in the writeup.

Usage:
    python scripts/collect_metrics.py logs/ --json-out metrics.json --csv-out metrics.csv

Uses the standard library only: the runtime bundle must not grow a data
dependency for this.
"""

from __future__ import annotations

import argparse
import csv
import json
import pathlib
import re
import sys
from collections.abc import Iterable
from typing import Any

MARKER = re.compile(r"TRACE_METRICS\s+(\{.*\})\s*$")
LOG_SUFFIXES = (".log", ".txt", ".jsonl", ".out", ".json")

COLUMNS = [
    "task_id",
    "discipline",
    "model_api",
    "score",
    "runtime_sec",
    "tokens_in",
    "tokens_out",
    "cache_read_tokens",
    "est_cost_usd",
    "blackboard_prunes",
    "atms_stale_invalidations",
    "qualitative_gate_catches",
    "nogood_blocks",
    "checkpoints",
    "checkpoint_tokens_saved",
    "done_gate_bounces",
    "finish_verified",
    "failure_tag",
]
NUMERIC = {
    "runtime_sec",
    "tokens_in",
    "tokens_out",
    "cache_read_tokens",
    "est_cost_usd",
    "blackboard_prunes",
    "atms_stale_invalidations",
    "qualitative_gate_catches",
    "nogood_blocks",
    "checkpoints",
    "checkpoint_tokens_saved",
    "done_gate_bounces",
}


def log_files(paths: Iterable[str]) -> list[pathlib.Path]:
    """Expand files and directories into a sorted list of candidate logs."""
    found: list[pathlib.Path] = []
    for raw in paths:
        path = pathlib.Path(raw)
        if path.is_dir():
            found.extend(
                item
                for item in path.rglob("*")
                if item.is_file() and item.suffix.lower() in LOG_SUFFIXES
            )
        elif path.is_file():
            found.append(path)
        else:
            print(f"skip (not found): {path}", file=sys.stderr)
    return sorted(set(found))


def parse_line(line: str) -> dict[str, Any] | None:
    """Return the telemetry record on one log line, or ``None``."""
    match = MARKER.search(line)
    if not match:
        return None
    try:
        record = json.loads(match.group(1))
    except ValueError:
        return None
    return record if isinstance(record, dict) and "task_id" in record else None


def read_records(paths: Iterable[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return ``(records, skipped)`` for every ``TRACE_METRICS`` line found."""
    records: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for path in log_files(paths):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            skipped.append({"file": str(path), "reason": f"unreadable: {exc}"})
            continue
        for number, line in enumerate(text.splitlines(), start=1):
            if "TRACE_METRICS" not in line:
                continue
            record = parse_line(line)
            if record is None:
                skipped.append({"file": str(path), "line": number, "reason": "unparsable"})
                continue
            record.setdefault("run_id", path.stem)
            record["_source"] = str(path)
            records.append(record)
    return records, skipped


def dedupe(records: Iterable[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Keep the last record per ``(task_id, run_id)``; return rows and drops."""
    kept: dict[tuple[str, str], dict[str, Any]] = {}
    dropped = 0
    for record in records:
        key = (str(record.get("task_id", "")), str(record.get("run_id", "")))
        if key in kept:
            dropped += 1
        kept[key] = record
    return list(kept.values()), dropped


def _number(value: Any) -> float:
    """Coerce a telemetry field to a float, treating ``None`` as 0."""
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return 0.0


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate the run-level numbers the writeup reports."""
    count = len(rows)
    tokens_in = sum(_number(row.get("tokens_in")) for row in rows)
    tokens_out = sum(_number(row.get("tokens_out")) for row in rows)
    cache = sum(_number(row.get("cache_read_tokens")) for row in rows)
    cost = sum(_number(row.get("est_cost_usd")) for row in rows)
    runtimes = [_number(row.get("runtime_sec")) for row in rows]
    scored = [row for row in rows if isinstance(row.get("score"), (int, float))]
    failures: dict[str, int] = {}
    for row in rows:
        tag = str(row.get("failure_tag") or "unknown")
        failures[tag] = failures.get(tag, 0) + 1
    return {
        "tasks": count,
        "scored_tasks": len(scored),
        "mean_score": round(sum(_number(row["score"]) for row in scored) / len(scored), 4)
        if scored
        else None,
        "mean_runtime_sec": round(sum(runtimes) / count, 3) if count else 0.0,
        "total_runtime_sec": round(sum(runtimes), 3),
        "tokens_in": int(tokens_in),
        "tokens_out": int(tokens_out),
        "total_tokens": int(tokens_in + tokens_out),
        "cache_read_tokens": int(cache),
        "cache_hit_ratio": round(cache / (cache + tokens_in), 4) if (cache + tokens_in) else 0.0,
        "total_est_cost_usd": round(cost, 6),
        "failure_tags": dict(sorted(failures.items())),
    }


def write_csv(rows: list[dict[str, Any]], path: str) -> None:
    """Write the flat per-task table."""
    target = pathlib.Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for row in sorted(rows, key=lambda item: str(item.get("task_id", ""))):
            writer.writerow({column: row.get(column) for column in COLUMNS})


def write_json(summary: dict[str, Any], rows: list[dict[str, Any]], path: str) -> None:
    """Write the summary plus the deduplicated per-task rows."""
    target = pathlib.Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "summary": summary,
        "tasks": [
            {column: row.get(column) for column in COLUMNS}
            for row in sorted(rows, key=lambda item: str(item.get("task_id", "")))
        ],
    }
    target.write_text(json.dumps(payload, indent=2, sort_keys=False) + "\n", encoding="utf-8")


def report(summary: dict[str, Any], rows: list[dict[str, Any]], dropped: int, skipped: int) -> None:
    """Print the short stdout summary."""
    print(f"tasks: {summary['tasks']} (deduplicated, {dropped} duplicate line(s) dropped)")
    if summary["scored_tasks"]:
        print(f"mean score: {summary['mean_score']} over {summary['scored_tasks']} scored task(s)")
    print(f"mean runtime: {summary['mean_runtime_sec']:.1f} s")
    print(
        f"tokens: {summary['tokens_in']} in / {summary['tokens_out']} out "
        f"({summary['total_tokens']} total)"
    )
    print(f"cache hit ratio: {summary['cache_hit_ratio']:.2%}")
    print(f"total est cost: ${summary['total_est_cost_usd']:.4f}")
    if summary["failure_tags"]:
        tags = ", ".join(f"{name}={count}" for name, count in summary["failure_tags"].items())
        print(f"failure tags: {tags}")
    if skipped:
        print(f"skipped {skipped} unparsable line(s)", file=sys.stderr)
    if not rows:
        print("no TRACE_METRICS lines found", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    """Parse arguments, scan the logs, and write the outputs."""
    parser = argparse.ArgumentParser(description="Collect TRACE_METRICS lines from logs")
    parser.add_argument("paths", nargs="+", help="log files and/or directories to scan")
    parser.add_argument("--json-out", help="write the summary + rows as JSON here")
    parser.add_argument("--csv-out", help="write the flat per-task table as CSV here")
    args = parser.parse_args(argv)

    records, skipped = read_records(args.paths)
    rows, dropped = dedupe(records)
    summary = summarize(rows)
    report(summary, rows, dropped, len(skipped))
    if args.json_out:
        write_json(summary, rows, args.json_out)
        print(f"wrote {args.json_out}")
    if args.csv_out:
        write_csv(rows, args.csv_out)
        print(f"wrote {args.csv_out}")
    return 0 if rows else 1


if __name__ == "__main__":
    raise SystemExit(main())
