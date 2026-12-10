"""Downloader: Fargate service (0-N tasks on Fargate Spot) that archives one file per SQS message.

Download to the task's ephemeral disk -> sha256 -> S3 (bucket versioning keeps every copy)
-> conditional DynamoDB put (idempotent commit) -> update current state -> queue media processing.
"""
import hashlib
import json
import os
import re
import sys
import tempfile
import time

import boto3

from .catalog import file_type, parse_course
from .config import settings, user_token
from .log import log_event, utc_now
from .moodle import Moodle
from .store import Store
from .worker_loop import Loop, PermanentError

PROCESSABLE = re.compile(r"^(video/|application/pdf$)")


def s3_key(msg: dict) -> str:
    """users/<u>/courses/<Course (CODE)>/<HKxxx|Video|Khác>/<file type>/<section>/<cmid-module>/<path>/<file>.

    The semester level is always there in S3 so keys never move when a course shows up in another
    semester later; the web app hides it for courses that have only one semester.
    """
    def clean(text: str) -> str:
        return re.sub(r"[^\w.\- ()]+", "_", text).strip()[:120] or "_"
    info = parse_course(msg["course_name"])
    return "/".join([
        "users", msg["user"], "courses", clean(info.folder), clean(info.semester),
        clean(file_type(msg["filename"], msg.get("mimetype", ""))), clean(msg["section"]),
        f"{msg['cmid']}-{clean(msg['module_name'])}", *[clean(p) for p in msg["filepath"].strip("/").split("/") if p],
        clean(msg["filename"]),
    ])


class Downloader:
    def __init__(self, moodle_for, store_for, s3, bucket: str, sqs=None, process_queue_url: str = "",
                 sns=None, topic_arn: str = "", max_bytes: int = 5 * 1024**3, work_dir: str = "/tmp",
                 admin_user: str = ""):
        """moodle_for(user) and store_for(user) give that user's LMS client and archive store."""
        self.moodle_for, self.store_for, self.s3, self.bucket = moodle_for, store_for, s3, bucket
        self.admin_user = admin_user
        self.sqs, self.process_queue_url = sqs, process_queue_url
        self.sns, self.topic_arn = sns, topic_arn
        self.max_bytes, self.work_dir = max_bytes, work_dir

    def __call__(self, msg: dict, receives: int = 1):
        if not msg.get("user"):
            raise PermanentError("message has no user")
        # Locals, not attributes: several threads share this handler (DOWNLOAD_CONCURRENCY).
        moodle, store = self.moodle_for(msg["user"]), self.store_for(msg["user"])
        os.makedirs(self.work_dir, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=self.work_dir) as tmp:
            sha, size = self._download(moodle, msg, tmp)
            tmp.flush()
            current = store.get_file(msg["course_id"], msg["key"]) or {}
            if current.get("current_sha256") == sha:
                # Lecturer touched the file but the bytes are identical: no new version.
                store.set_current(msg["course_id"], msg["key"], status="archived",
                                       archived_modified=msg["timemodified"], archived_size=size,
                                       archived_remote_size=msg["filesize"])
                log_event("file_unchanged", key=msg["key"])
                return
            key = s3_key(msg)
            tmp.seek(0)
            put = self.s3.put_object(Bucket=self.bucket, Key=key, Body=tmp, ContentType=msg["mimetype"],
                                     Metadata={"moodle-key": msg["key"][:200], "sha256": sha})
            version_id = put.get("VersionId", "null")
        archived_at = utc_now()
        is_new = store.add_version(msg["key"], msg["timemodified"], sha, s3_key=key, s3_version=version_id,
                                        size=size, archived_at=archived_at, filename=msg["filename"],
                                        course_id=msg["course_id"], course_name=msg["course_name"],
                                        change=msg.get("change", "NEW"))
        store.set_current(msg["course_id"], msg["key"], status="archived", current_sha256=sha,
                               current_s3_key=key, current_s3_version=version_id, archived_modified=msg["timemodified"],
                               archived_size=size, archived_remote_size=msg["filesize"], archived_at=archived_at,
                               name_lc=msg["filename"].lower())
        log_event("file_archived", key=msg["key"], bytes=size, duplicate=not is_new, change=msg.get("change"))
        if not is_new:
            return  # duplicate SQS delivery: already committed, nothing else to do
        if self.sqs and self.process_queue_url and PROCESSABLE.match(msg["mimetype"]):
            self.sqs.send_message(QueueUrl=self.process_queue_url, MessageBody=json.dumps({
                **msg, "sha256": sha, "s3_key": key, "s3_version": version_id,
                "version_sk": f"VER#{msg['timemodified']:012d}#{sha}"}))
        if self.sns and self.topic_arn and msg.get("notify") and msg["user"] == self.admin_user:
            verb = "updated" if msg.get("change") == "CHANGED" else "uploaded"
            self.sns.publish(TopicArn=self.topic_arn, Subject=f"[CourseVault] New file in {msg['course_name']}"[:100],
                             Message=f"{msg['filename']} was {verb} in {msg['course_name']} / {msg['section']}.")

    def _download(self, moodle, msg: dict, out) -> tuple[str, int]:
        url = moodle.download_url(msg["fileurl"])
        digest, size = hashlib.sha256(), 0
        with moodle.http.get(url, stream=True, timeout=(10, 120)) as r:
            if r.status_code in (403, 404):
                raise PermanentError(f"HTTP {r.status_code} for {msg['filename']}")
            r.raise_for_status()
            ctype = r.headers.get("content-type", "")
            if "application/json" in ctype:
                # Moodle answers file errors with a JSON exception and status 200.
                raise PermanentError(f"Moodle error: {r.text[:200]}")
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                size += len(chunk)
                if size > self.max_bytes:
                    raise PermanentError(f"{msg['filename']} is larger than {self.max_bytes} bytes")
                digest.update(chunk)
                out.write(chunk)
        return digest.hexdigest(), size


def main() -> int:
    s = settings()
    clients: dict[str, tuple[float, Moodle]] = {}

    def moodle_for(user: str) -> Moodle:
        # Cache each user's client for 10 minutes so a re-linked key is picked up without a restart.
        hit = clients.get(user)
        if hit and time.monotonic() - hit[0] < 600:
            return hit[1]
        token = user_token(user, s)
        if not token:
            raise PermanentError(f"user {user} has no LMS key linked")
        clients[user] = (time.monotonic(), Moodle(s.moodle_url, token, interval=0))
        return clients[user][1]

    def store_for(user: str) -> Store:
        return Store(s.table, user=user)

    handler = Downloader(moodle_for, store_for, boto3.client("s3"), s.bucket, boto3.client("sqs"),
                         s.process_queue_url, boto3.client("sns"), s.topic_arn, s.max_file_bytes, s.work_dir,
                         s.admin_user)
    Loop(s.download_queue_url, handler, "downloader", visibility=300,
         concurrency=int(os.environ.get("DOWNLOAD_CONCURRENCY", "4"))).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
