"""AWS-side observation for the S9 scaling scenarios (needs boto3 and Learner Lab credentials).

FleetObserver samples the Auto Scaling group and the Servers table every few seconds, so the
timeline is finer than CloudWatch's one-minute points. fetch_cloudwatch() then pulls the
Fleet Manager's own metrics (namespace Quiz/FleetManager), the Auto Scaling group metrics and
the game servers' CPU for the same window, and scaling_activities() lists what the group did.
"""
import threading
from collections import Counter
from datetime import datetime, timezone

import boto3
from clock import now

HEARTBEAT_FRESH_SEC = 30

FM_METRICS = ["ActiveServers", "EmptyServers", "BusyServers", "PendingInstances", "DesiredCapacity",
              "ScaleOutCount", "ScaleInCount", "DeadServers", "ExpiredGames"]
ASG_METRICS = ["GroupDesiredCapacity", "GroupInServiceInstances", "GroupPendingInstances",
               "GroupTerminatingInstances"]


def _iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


class FleetObserver(threading.Thread):
    """Samples the fleet every `interval` seconds in a background thread."""

    def __init__(self, asg_name, interval=5.0, servers_table="Servers"):
        super().__init__(daemon=True)
        self.asg_name = asg_name
        self.interval = interval
        self.servers_table = servers_table
        self.asg = boto3.client("autoscaling")
        self.ddb = boto3.client("dynamodb")
        self.samples = []
        self.errors = []
        self._stop_event = threading.Event()
        self._lock = threading.Lock()

    def sample(self):
        group = self.asg.describe_auto_scaling_groups(
            AutoScalingGroupNames=[self.asg_name])["AutoScalingGroups"][0]
        states = Counter(i["LifecycleState"] for i in group["Instances"])
        rows = []
        for page in self.ddb.get_paginator("scan").paginate(TableName=self.servers_table, ConsistentRead=True):
            for item in page["Items"]:
                rows.append({
                    "serverId": item["serverId"]["S"],
                    "status": item.get("status", {}).get("S"),
                    "address": item.get("address", {}).get("S"),
                    "reserved": int(item.get("reserved", {}).get("N", 0)),
                    "capacity": int(item.get("capacity", {}).get("N", 0)),
                    "connected": int(item.get("connected", {}).get("N", 0)),
                    "heartbeatAt": int(item.get("heartbeatAt", {}).get("N", 0)),
                })
        t_now = now()
        live = [r for r in rows if r["status"] == "ACTIVE" and t_now - r["heartbeatAt"] <= HEARTBEAT_FRESH_SEC]
        return {
            "t": t_now,
            "desired": group["DesiredCapacity"], "min": group["MinSize"], "max": group["MaxSize"],
            "in_service": states.get("InService", 0),
            "pending": sum(n for s, n in states.items() if s.startswith("Pending")),
            "terminating": sum(n for s, n in states.items() if s.startswith("Terminating")),
            "active": len(live),
            "busy": sum(1 for r in live if r["reserved"] > 0),
            "empty": sum(1 for r in live if r["reserved"] == 0),
            "draining": sum(1 for r in rows if r["status"] == "DRAINING"),
            "dead": sum(1 for r in rows if r["status"] == "DEAD"),
            "reserved_total": sum(r["reserved"] for r in live),
            "capacity_total": sum(r["capacity"] for r in live),
            "connected_total": sum(r["connected"] for r in live),
            "servers": rows,
        }

    def run(self):
        while not self._stop_event.is_set():
            try:
                s = self.sample()
                with self._lock:
                    self.samples.append(s)
            except Exception as exc:  # noqa: BLE001 - keep sampling; record why a point is missing
                self.errors.append({"t": now(), "error": repr(exc)})
            self._stop_event.wait(self.interval)

    def stop(self):
        self._stop_event.set()
        self.join(timeout=self.interval * 3)

    def latest(self):
        with self._lock:
            return self.samples[-1] if self.samples else None

    def between(self, start, end):
        with self._lock:
            return [s for s in self.samples if start <= s["t"] <= end]

    def server_for(self, ws_url):
        """serverId whose address matches a game's wsUrl (ws://ip:8080/ws), if known."""
        latest = self.latest() or {"servers": []}
        for row in latest["servers"]:
            if row["address"] and ws_url.startswith(row["address"]):
                return row["serverId"]
        return None


def fetch_cloudwatch(asg_name, start, end, period=60):
    """One-minute CloudWatch series for the window [start, end] (epoch seconds)."""
    cw = boto3.client("cloudwatch")
    queries = []
    for name in FM_METRICS:
        queries.append({"Id": f"fm_{name.lower()}", "Label": f"FleetManager {name}", "ReturnData": True,
                        "MetricStat": {"Metric": {"Namespace": "Quiz/FleetManager", "MetricName": name,
                                                  "Dimensions": []},
                                       "Period": period, "Stat": "Maximum"}})
    for name in ASG_METRICS:
        queries.append({"Id": f"asg_{name.lower()}", "Label": f"AutoScaling {name}", "ReturnData": True,
                        "MetricStat": {"Metric": {"Namespace": "AWS/AutoScaling", "MetricName": name,
                                                  "Dimensions": [{"Name": "AutoScalingGroupName",
                                                                  "Value": asg_name}]},
                                       "Period": period, "Stat": "Average"}})
    queries.append({"Id": "ec2_cpu", "Label": "EC2 CPUUtilization (group average)", "ReturnData": True,
                    "MetricStat": {"Metric": {"Namespace": "AWS/EC2", "MetricName": "CPUUtilization",
                                              "Dimensions": [{"Name": "AutoScalingGroupName",
                                                              "Value": asg_name}]},
                                   "Period": period, "Stat": "Average"}})
    out = {}
    kwargs = {"MetricDataQueries": queries, "ScanBy": "TimestampAscending",
              "StartTime": datetime.fromtimestamp(start - period, timezone.utc),
              "EndTime": datetime.fromtimestamp(end + period, timezone.utc)}
    while True:
        resp = cw.get_metric_data(**kwargs)
        for r in resp["MetricDataResults"]:
            entry = out.setdefault(r["Id"], {"label": r["Label"], "points": []})
            entry["points"].extend({"t": ts.timestamp(), "value": v}
                                   for ts, v in zip(r["Timestamps"], r["Values"]))
        if not resp.get("NextToken"):
            break
        kwargs["NextToken"] = resp["NextToken"]
    for entry in out.values():
        entry["points"].sort(key=lambda p: p["t"])
    return out


def scaling_activities(asg_name, since):
    """The group's scaling activities (launch / terminate) that started after `since`."""
    asg = boto3.client("autoscaling")
    found = []
    for page in asg.get_paginator("describe_scaling_activities").paginate(AutoScalingGroupName=asg_name):
        for a in page["Activities"]:
            started = a["StartTime"].timestamp()
            if started < since:
                return sorted(found, key=lambda x: x["start"])
            found.append({"start": started,
                          "end": a["EndTime"].timestamp() if a.get("EndTime") else None,
                          "status": a["StatusCode"], "description": a["Description"],
                          "cause": a.get("Cause", "")[:300]})
    return sorted(found, key=lambda x: x["start"])


def fleet_manager_settings(function_name="quiz-fleet-manager"):
    """The Fleet Manager's environment (SPARE_SERVERS, EMPTY_BEFORE_DRAIN_SEC, ...), or {}."""
    try:
        cfg = boto3.client("lambda").get_function_configuration(FunctionName=function_name)
        return cfg.get("Environment", {}).get("Variables", {})
    except Exception:  # noqa: BLE001
        return {}
