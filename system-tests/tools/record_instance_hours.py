"""Instance-hours of the game-server fleet, for cost (S6 and every stress run).

  --baseline            S6: the minimum fleet (one active server and one spare) for
                        --hours hours, priced from config/aws.yaml. Makes no AWS call.
  --start/--end         instance-hours of the ASG's instances inside that window
                        (UTC, ISO 8601; --end defaults to now), and how they compare
                        with the baseline for the same window.
  --instance-type/--price
                        override config/aws.yaml's instance type and price per hour
                        (S8 runs on t3.small).
  --dry-run             print the AWS call instead of making it.

The JSON result goes to stdout; redirect it to keep it.

Instances are found by their ``aws:autoscaling:groupName`` tag. EC2 lists a terminated
instance for about an hour only, so run this right after a stress run.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # testkit without install

from testkit.settings import AwsSettings, load_settings  # noqa: E402

STOP_TIME = re.compile(r"\((\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) GMT\)")


def overlap_hours(start: datetime, end: datetime, w_start: datetime, w_end: datetime) -> float:
    """Hours of [start, end] that fall inside the window [w_start, w_end]."""
    seconds = (min(end, w_end) - max(start, w_start)).total_seconds()
    return max(seconds, 0) / 3600


def stop_time(reason: str) -> datetime | None:
    """When an instance stopped, from its StateTransitionReason, e.g.
    ``User initiated (2026-12-02 18:04:31 GMT)``."""
    found = STOP_TIME.search(reason or "")
    if not found:
        return None
    return datetime.strptime(found.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)


def baseline(aws: AwsSettings, hours: float) -> dict[str, Any]:
    servers = aws.min_active_servers + aws.min_spare_servers
    instance_hours = servers * hours
    return {
        "kind": "baseline",
        "servers": servers,
        "hours": hours,
        "instance_type": aws.instance_type,
        "price_per_hour": aws.price_per_hour,
        "instance_hours": instance_hours,
        "cost_usd": round(instance_hours * aws.price_per_hour, 4),
    }


def window(
    aws: AwsSettings, instances: list[dict[str, Any]], w_start: datetime, w_end: datetime
) -> dict[str, Any]:
    """Instance-hours of ``instances`` (EC2 describe_instances items) inside the window."""
    rows = []
    for inst in instances:
        launched = inst["LaunchTime"]
        stopped = None
        if inst["State"]["Name"] in ("shutting-down", "terminated", "stopping", "stopped"):
            stopped = stop_time(inst.get("StateTransitionReason", ""))
        hours = overlap_hours(launched, stopped or w_end, w_start, w_end)
        rows.append({
            "id": inst["InstanceId"],
            "launched": launched.isoformat(),
            "stopped": stopped.isoformat() if stopped else None,
            "hours": round(hours, 4),
        })  # fmt: skip
    total = sum(r["hours"] for r in rows)
    base = baseline(aws, (w_end - w_start).total_seconds() / 3600)
    return {
        "kind": "window",
        "asg_name": aws.asg_name,
        "start": w_start.isoformat(),
        "end": w_end.isoformat(),
        "instances": rows,
        "instance_hours": round(total, 4),
        "cost_usd": round(total * aws.price_per_hour, 4),
        "baseline_instance_hours": base["instance_hours"],
        "vs_baseline": round(total / base["instance_hours"], 3) if base["instance_hours"] else None,
    }


def describe_instances(aws: AwsSettings) -> list[dict[str, Any]]:
    import boto3  # only needed for a real call

    ec2 = boto3.client("ec2", region_name=aws.region)
    pages = ec2.get_paginator("describe_instances").paginate(Filters=_filters(aws))
    return [i for page in pages for r in page["Reservations"] for i in r["Instances"]]


def _filters(aws: AwsSettings) -> list[dict[str, Any]]:
    return [{"Name": "tag:aws:autoscaling:groupName", "Values": [aws.asg_name]}]


def _utc(text: str) -> datetime:
    t = datetime.fromisoformat(text)
    return t.replace(tzinfo=UTC) if t.tzinfo is None else t.astimezone(UTC)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--baseline", action="store_true", help="S6: minimum fleet, no AWS call")
    parser.add_argument("--hours", type=float, default=1.0, help="baseline length (default 1)")
    parser.add_argument("--start", type=_utc, help="window start, UTC ISO 8601")
    parser.add_argument("--end", type=_utc, help="window end, UTC ISO 8601 (default now)")
    parser.add_argument("--instance-type", help="override config/aws.yaml instance_type")
    parser.add_argument("--price", type=float, help="override config/aws.yaml price_per_hour")
    parser.add_argument("--dry-run", action="store_true", help="print the AWS call only")
    args = parser.parse_args(argv)

    aws = load_settings("aws").aws
    if aws is None:
        parser.error("config/aws.yaml has no aws section")
    if args.instance_type:
        aws = dataclasses.replace(aws, instance_type=args.instance_type)
    if args.price is not None:
        aws = dataclasses.replace(aws, price_per_hour=args.price)
    if args.baseline:
        result = baseline(aws, args.hours)
    else:
        if args.start is None:
            parser.error("--start is required without --baseline")
        if args.dry_run:
            print(f"ec2.describe_instances(Filters={_filters(aws)})  # region {aws.region}")
            return 0
        end = args.end or datetime.now(UTC)
        result = window(aws, describe_instances(aws), args.start, end)

    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
