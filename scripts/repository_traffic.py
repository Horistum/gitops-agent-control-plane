#!/usr/bin/env python3
"""Compare seven full UTC days of GitHub traffic on either side of a change."""
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys

if __package__:
    from .github_settings import GhApi, ROOT, load_config
else:
    from github_settings import GhApi, ROOT, load_config

METRICS = ("views", "clones")
DAY = timedelta(days=1)
WEEK = 7 * DAY


def checked_count(value: int) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("Invalid traffic count")
    return value


def total(payload: dict, metric: str, start: date, today: date) -> int:
    """Count sparse buckets only if the daily values account for the full response."""
    if not isinstance(payload, dict) or not isinstance(payload.get(metric), list):
        raise ValueError(f"Missing daily {metric} data")
    days = {}
    for row in payload[metric]:
        stamp = row["timestamp"]
        day = date.fromisoformat(stamp[:10])
        if stamp != f"{day}T00:00:00Z" or day in days or not today - 14 * DAY <= day <= today:
            raise ValueError(f"Invalid or duplicate daily {metric} bucket")
        days[day] = checked_count(row["count"])
    if sum(days.values()) != checked_count(payload["count"]):
        raise ValueError(f"Incomplete daily {metric} breakdown")
    return sum(value for day, value in days.items() if start <= day < start + WEEK)


def collect(api: GhApi, start: date, today: date) -> dict:
    # Reserve one of GitHub's 14 days for today's partial bucket.
    if not today - 13 * DAY <= start <= today - WEEK:
        raise ValueError(f"Capture this window between {start + WEEK} and {start + 13 * DAY} UTC")
    counts = {}
    for metric in METRICS:
        result = api.get(f"{api.prefix}/traffic/{metric}?per=day")
        if result["status"] != 200:
            raise ValueError(f"Cannot read {metric} (status {result['status']}). Check gh and traffic access.")
        counts[metric] = total(result["data"], metric, start, today)
    return counts


def measure(action: str, change: date, baseline: Path, today: date) -> str:
    config = load_config()
    api = GhApi(config["repository"])
    key = {"repository": config["repository"], "change_utc": change.isoformat()}
    if action == "before":
        if baseline.resolve().is_relative_to(ROOT):
            raise ValueError("Store the baseline outside the checkout")
        counts = collect(api, change - WEEK, today)
        fd = os.open(baseline, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump({**key, **counts}, stream, indent=2)
        return f"Saved {baseline}. Compare on {change + 9 * DAY} UTC."

    before = json.loads(baseline.read_text())
    if not isinstance(before, dict) or any(before.get(k) != v for k, v in key.items()):
        raise ValueError("Baseline repository or change date does not match")
    after = collect(api, change + DAY, today)
    lines = [f"UTC: {change - WEEK} to {change - DAY} vs {change + DAY} to {change + WEEK}"]
    for metric in METRICS:
        old, new = checked_count(before[metric]), after[metric]
        percent = f"{(new - old) / old:+.1%}" if old else "n/a"
        lines.append(f"{metric}: {old} -> {new} ({new - old:+d}, {percent})")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("before", "after"))
    parser.add_argument("change", type=date.fromisoformat, help="Change date in UTC (YYYY-MM-DD)")
    parser.add_argument("baseline", type=Path, help="Local baseline file outside the checkout")
    args = parser.parse_args()
    try:
        print(measure(args.action, args.change, args.baseline, datetime.now(timezone.utc).date()))
    except (OSError, KeyError, TypeError, ValueError, OverflowError) as exc:
        print(f"Traffic measurement failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
