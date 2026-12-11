"""Game-server CPU and network, and the fleet's scaling activity, for one run's window.

For every instance of the game-server ASG alive inside ``--start``..``--end`` (found as
in ``record_instance_hours.py``): 1-minute ``CPUUtilization`` (average and maximum),
``NetworkIn`` and ``NetworkOut`` (bytes per minute). Also the ASG's scaling activities
that started inside the window (scale-outs and scale-ins, for S8).

Writes ``cloudwatch.csv`` and ``scaling.json`` into ``--out-dir`` (usually the run's
``results/<run_id>/`` folder). ``--dry-run`` prints the AWS calls instead.

Detailed monitoring gives 1-minute points for about 15 days; run it soon after the run.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # testkit without install

from record_instance_hours import _filters, _utc, describe_instances, stop_time  # noqa: E402

from testkit.settings import AwsSettings, load_settings  # noqa: E402

PERIOD_S = 60
METRICS = [  # (metric, statistic, column)
    ("CPUUtilization", "Average", "cpu_avg"),
    ("CPUUtilization", "Maximum", "cpu_max"),
    ("NetworkIn", "Sum", "network_in_bytes"),
    ("NetworkOut", "Sum", "network_out_bytes"),
]
COLUMNS = ["time", "instance_id"] + [c for _, _, c in METRICS]


def alive_in(inst: dict[str, Any], start: datetime, end: datetime) -> bool:
    stopped = None
    if inst["State"]["Name"] in ("shutting-down", "terminated", "stopping", "stopped"):
        stopped = stop_time(inst.get("StateTransitionReason", ""))
    return inst["LaunchTime"] < end and (stopped is None or stopped > start)


def metric_rows(cw: Any, instance_id: str, start: datetime, end: datetime) -> list[dict[str, Any]]:
    """One row per minute for one instance, all four columns."""
    rows: dict[datetime, dict[str, Any]] = {}
    for metric, stat, column in METRICS:
        resp = cw.get_metric_statistics(**_metric_call(metric, stat, instance_id, start, end))
        for point in resp["Datapoints"]:
            t = point["Timestamp"]
            row = rows.setdefault(t, {"time": t.isoformat(), "instance_id": instance_id})
            row[column] = point[stat]
    return [rows[t] for t in sorted(rows)]


def _metric_call(
    metric: str, stat: str, instance_id: str, start: datetime, end: datetime
) -> dict[str, Any]:
    return {
        "Namespace": "AWS/EC2",
        "MetricName": metric,
        "Dimensions": [{"Name": "InstanceId", "Value": instance_id}],
        "StartTime": start,
        "EndTime": end,
        "Period": PERIOD_S,
        "Statistics": [stat],
    }


def scaling_activities(aws: AwsSettings, start: datetime, end: datetime) -> list[dict[str, Any]]:
    import boto3  # only needed for a real call

    asg = boto3.client("autoscaling", region_name=aws.region)
    pages = asg.get_paginator("describe_scaling_activities").paginate(
        AutoScalingGroupName=aws.asg_name
    )
    out = []
    for page in pages:
        for a in page["Activities"]:
            if start <= a["StartTime"] <= end:
                out.append({
                    "start": a["StartTime"].isoformat(),
                    "end": a["EndTime"].isoformat() if a.get("EndTime") else None,
                    "status": a.get("StatusCode"),
                    "description": a.get("Description"),
                    "cause": a.get("Cause"),
                })  # fmt: skip
    return sorted(out, key=lambda a: a["start"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--start", type=_utc, required=True, help="window start, UTC ISO 8601")
    parser.add_argument("--end", type=_utc, help="window end, UTC ISO 8601 (default now)")
    parser.add_argument("--out-dir", type=Path, required=True, help="folder for the two files")
    parser.add_argument("--dry-run", action="store_true", help="print the AWS calls only")
    args = parser.parse_args(argv)

    aws = load_settings("aws").aws
    if aws is None:
        parser.error("config/aws.yaml has no aws section")
    start, end = args.start, args.end or datetime.now(UTC)
    if args.dry_run:
        example = _metric_call("<metric>", "<statistic>", "<instance-id>", start, end)
        print(f"ec2.describe_instances(Filters={_filters(aws)})  # region {aws.region}")
        print(f"cloudwatch.get_metric_statistics(**{example})  # per instance and metric:")
        print(f"    {[(m, s) for m, s, _ in METRICS]}")
        print(f"autoscaling.describe_scaling_activities(AutoScalingGroupName={aws.asg_name!r})")
        return 0

    import boto3  # only needed for a real call

    cw = boto3.client("cloudwatch", region_name=aws.region)
    instances = [i for i in describe_instances(aws) if alive_in(i, start, end)]
    args.out_dir.mkdir(parents=True, exist_ok=True)
    with (args.out_dir / "cloudwatch.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, COLUMNS, lineterminator="\n")
        writer.writeheader()
        for inst in instances:
            writer.writerows(metric_rows(cw, inst["InstanceId"], start, end))
    activities = scaling_activities(aws, start, end)
    (args.out_dir / "scaling.json").write_text(json.dumps(activities, indent=1), encoding="utf-8")
    print(f"{len(instances)} instance(s), {len(activities)} scaling activities -> {args.out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
