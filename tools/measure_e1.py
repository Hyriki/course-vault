#!/usr/bin/env python3
"""E1 backfill numbers for one user's most recent scan, from what CourseVault already records.

    python3 tools/measure_e1.py m35223

Needs only Python 3 and the AWS CLI signed in to the project (aws login --region ap-southeast-2).
Run it after the download queue is empty (./coursevault status shows downloader running 0, or the
dashboard's queue depth is 0). Reads, never writes.

Where each number comes from:
  files / GB        version items archived since the scan started (DynamoDB, GSI "gsi1": U#<u>#VERSIONS)
  backfill time     last version's archived_at minus the scan start (the scan id starts with its UTC time)
  scale-out delay   first "has started N tasks" event of the downloader service after the scan started
                    (ECS service events), minus the first file's detection time (first_seen)
  archive latency   per file: archived_at minus first_seen (crawler detection), median and p95
"""
import json
import statistics
import subprocess
import sys
from datetime import datetime

TABLE = "coursevault"
CLUSTER = "coursevault"


def aws(*args) -> dict:
    out = subprocess.run(["aws", *args, "--output", "json"], check=True, capture_output=True, text=True).stdout
    return json.loads(out) if out.strip() else {}


def ts(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def query(pk: str, index: str = "", since: str = "") -> list[dict]:
    key = "gsi1pk" if index else "pk"
    expr, values = f"{key} = :p", {":p": {"S": pk}}
    if since:
        expr += " AND gsi1sk >= :s"
        values[":s"] = {"S": since}
    args = ["dynamodb", "query", "--table-name", TABLE, "--key-condition-expression", expr,
            "--expression-attribute-values", json.dumps(values)]
    if index:
        args += ["--index-name", index]
    return aws(*args).get("Items", [])


def s(item: dict, name: str) -> str:
    v = item.get(name, {})
    return v.get("S") or v.get("N") or ""


def fmt(seconds: float) -> str:
    seconds = round(seconds)
    return f"{seconds // 60} min {seconds % 60:02d} s" if seconds >= 60 else f"{seconds} s"


def main(user: str) -> int:
    ns = f"U#{user}#"
    scans = sorted(query(ns + "SCAN"), key=lambda i: s(i, "sk"))
    if not scans:
        print(f"No scans for {user}. Sign in, press Scan now, wait for the queue to empty, then run this again.")
        return 1
    scan = scans[-1]
    scan_id = s(scan, "sk")
    start = ts(scan_id.rsplit("-", 1)[0])

    versions = query(ns + "VERSIONS", index="gsi1", since=scan_id.rsplit("-", 1)[0])
    if not versions:
        print(f"Scan {scan_id} archived nothing (no new files). E1 needs a fresh archive: "
              f"./coursevault delete-user {user}, sign in again, Scan now.")
        return 1
    first_seen = {}
    for course in query(ns + "COURSES"):
        cid = s(course, "course_id")
        for f in query(ns + f"COURSE#{cid}"):
            if s(f, "first_seen"):
                first_seen[s(f, "file_key")] = ts(s(f, "first_seen"))

    archived = [ts(s(v, "archived_at")) for v in versions]
    sizes = [int(s(v, "size") or 0) for v in versions]
    latencies = sorted((ts(s(v, "archived_at")) - first_seen[s(v, "file_key")]).total_seconds()
                       for v in versions if s(v, "file_key") in first_seen)
    detected = min(first_seen[s(v, "file_key")] for v in versions if s(v, "file_key") in first_seen)

    events = aws("ecs", "describe-services", "--cluster", CLUSTER, "--services", "downloader",
                 "--query", "services[0].events")
    starts = sorted(ts(e["createdAt"]) for e in events or []
                    if "has started" in e["message"] and ts(e["createdAt"]) >= start)
    desired_max = aws("ecs", "describe-services", "--cluster", CLUSTER, "--services", "downloader",
                      "--query", "services[0].deployments[0].desiredCount")

    p95 = latencies[max(0, round(0.95 * len(latencies)) - 1)] if latencies else 0
    print(f"E1 for {user}, scan {scan_id} (status {s(scan, 'status') or 'running'})")
    print(f"  Files / GB archived        {len(versions)} files / {sum(sizes) / 1024**3:.2f} GB")
    print(f"  Total backfill time        {fmt((max(archived) - start).total_seconds())}"
          f"   (scan start -> last archived file)")
    if starts:
        print(f"  Scale-out delay            {fmt((starts[0] - detected).total_seconds())}"
              f"   (first file detected -> first downloader task started)")
    else:
        print("  Scale-out delay            ? (no 'has started' event left in the service's last 100 events)")
    print(f"  Median / p95 latency       {fmt(statistics.median(latencies))} / {fmt(p95)}"
          f"   (detected -> archived, {len(latencies)} files)")
    print(f"  Downloader tasks started   {len(starts)} start events; desired now {desired_max}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    sys.exit(main(sys.argv[1]))
