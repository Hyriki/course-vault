"""Crawler: a one-off Fargate task (scheduled by EventBridge Scheduler, or started by "Scan now").

For each linked user (or only SCAN_USER when "Scan now" started it): list their courses with their
own LMS key, compare every file with their part of DynamoDB, and queue new/changed files for download.
"""
import json
import os
import re
import sys
import time
import uuid

import boto3

from .accounts import Accounts
from .config import settings, user_token
from .diff import plan_course
from .log import log_event, log_exception, utc_now
from .moodle import Moodle, TokenInvalid
from .store import Store


def run(moodle: Moodle, store: Store, sqs, queue_url: str, sns=None, topic_arn: str = "",
        course_filter: str = "", max_bytes: int = 5 * 1024**3, kick=None) -> dict:
    """kick(n): called with the running number of queued files, to start downloaders right away."""
    scan_id = utc_now() + "-" + uuid.uuid4().hex[:6]
    started = time.monotonic()
    totals = {"courses": 0, "new": 0, "changed": 0, "unchanged": 0, "removed": 0, "skipped": 0}
    me = moodle.site_info()
    courses = moodle.courses(me["userid"])
    if course_filter:
        courses = [c for c in courses if re.search(course_filter, c.get("fullname", ""), re.I)]
    log_event("scan_started", scan_id=scan_id, courses=len(courses), user=store.user)

    for course in courses:
        try:
            remote = moodle.files_in_course(course)
        except TokenInvalid:
            raise
        except Exception:
            log_exception("course_failed", course_id=course["id"])
            continue
        stored = store.files_in_course(course["id"])
        first_time = not stored  # first scan of a course = backfill, do not email for every file
        plan = plan_course(remote, stored, max_bytes)
        batch = []
        for change, files in (("NEW", plan.new), ("CHANGED", plan.changed)):
            for f in files:
                msg = f.to_message()
                store.upsert_seen(msg, scan_id, "queued")
                batch.append({**msg, "user": store.user, "change": change, "scan_id": scan_id,
                              "notify": not first_time})
        for f in plan.unchanged:
            store.upsert_seen(f.to_message(), scan_id, "archived")
        for f in plan.skipped:
            store.upsert_seen(f.to_message(), scan_id, "too_large")
        for item in plan.removed:
            store.mark_removed(course["id"], item["file_key"], scan_id)
        _send(sqs, queue_url, batch)
        if kick and batch:
            kick(totals["new"] + totals["changed"] + len(plan.new) + len(plan.changed))
        store.put_course(course["id"], course.get("fullname", str(course["id"])), scan_id,
                         course.get("shortname", "") or "", course.get("idnumber", "") or "")
        counts = {k: len(getattr(plan, k)) for k in ("new", "changed", "unchanged", "removed", "skipped")}
        for k, v in counts.items():
            totals[k] += v
        totals["courses"] += 1
        log_event("course_scanned", scan_id=scan_id, course_id=course["id"], **counts)

    totals["seconds"] = round(time.monotonic() - started, 1)
    store.put_scan(scan_id, status="ok", finished_at=utc_now(), **totals)
    log_event("scan_finished", scan_id=scan_id, **totals)
    if sns and topic_arn and (totals["changed"] or totals["removed"]):
        sns.publish(TopicArn=topic_arn, Subject="[CourseVault] scan finished",
                    Message=json.dumps(totals, indent=2))
    return totals


def _send(sqs, queue_url: str, messages: list[dict]):
    for i in range(0, len(messages), 10):
        chunk = messages[i:i + 10]
        sqs.send_message_batch(QueueUrl=queue_url, Entries=[
            {"Id": str(n), "MessageBody": json.dumps(m)} for n, m in enumerate(chunk)])


class DownloaderKick:
    """Start downloader tasks as soon as files are queued.

    The queue-depth alarm alone is slow from zero: SQS metrics for an idle queue can take several
    minutes to reach CloudWatch. So the crawler, which knows it just queued N files, raises the
    downloader service's desired count itself (never lowers it). The idle alarm still scales it
    back to 0 when the queue is empty.
    """

    def __init__(self, ecs, cluster: str, service: str, max_tasks: int, per_task: int = 15):
        self.ecs, self.cluster, self.service, self.max, self.per_task = ecs, cluster, service, max_tasks, per_task
        self.done = 0

    def __call__(self, queued: int):
        want = min(self.max, max(1, -(-queued // self.per_task)))
        if want <= self.done:
            return
        try:
            svc = self.ecs.describe_services(cluster=self.cluster, services=[self.service])["services"][0]
            if svc["desiredCount"] < want:
                self.ecs.update_service(cluster=self.cluster, service=self.service, desiredCount=want)
                log_event("downloader_kicked", desired=want, was=svc["desiredCount"], queued=queued)
            self.done = want
        except Exception:
            log_exception("downloader_kick_failed")


def scan_user(user: str, s, accounts: Accounts, sqs, sns, kick=None) -> int:
    token = user_token(user, s)
    if not token:
        log_event("scan_skipped", user=user, reason="no LMS key linked")
        return 0
    try:
        run(Moodle(s.moodle_url, token, s.request_interval), Store(s.table, user=user), sqs, s.download_queue_url,
            sns if user == s.admin_user else None, s.topic_arn, s.course_filter, s.max_file_bytes, kick)
        accounts.update(user, token_invalid=None)
        return 0
    except TokenInvalid as e:
        # Metric filter on this event raises the "token invalid" alarm; the web app shows a banner.
        log_event("token_invalid", user=user, error=str(e))
        accounts.update(user, token_invalid=True)
        if s.topic_arn and user == s.admin_user:
            sns.publish(TopicArn=s.topic_arn, Subject="[CourseVault] LMS key expired",
                        Message="Open CourseVault > Connect LMS and paste a new key.")
        return 2
    except Exception:
        log_exception("scan_failed", user=user)
        return 1


def main() -> int:
    s = settings()
    sns, sqs = boto3.client("sns"), boto3.client("sqs")
    accounts = Accounts(s.table)
    only = os.environ.get("SCAN_USER", "")
    users = [only] if only else accounts.usernames()
    kick = None
    if os.environ.get("ECS_CLUSTER"):
        kick = DownloaderKick(boto3.client("ecs"), os.environ["ECS_CLUSTER"],
                              os.environ.get("DOWNLOADER_SERVICE", "downloader"),
                              int(os.environ.get("DOWNLOADER_MAX_TASKS", "5")))
    codes = [scan_user(u, s, accounts, sqs, sns, kick) for u in users]  # one user at a time keeps LMS load low
    return max(codes, default=0)


if __name__ == "__main__":
    sys.exit(main())
