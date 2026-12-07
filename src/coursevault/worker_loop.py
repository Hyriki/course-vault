"""SQS long-polling loop shared by the downloader and the media processor.

Fargate-specific behaviour:
- SIGTERM (scale-in, Spot interruption, deployment): finish nothing new, let the current
  message's visibility expire so SQS hands it to another task.
- ECS task scale-in protection while a job runs, so autoscaling does not stop a busy task.
- A heartbeat extends the message visibility while long jobs (big videos) run.
"""
import json
import os
import signal
import threading

import boto3
import requests

from .log import log_event, log_exception


class PermanentError(Exception):
    """Bad input that will never succeed. The message is deleted after recording why."""


class Loop:
    def __init__(self, queue_url: str, handler, name: str, visibility: int = 300):
        self.queue_url = queue_url
        self.handler = handler
        self.name = name
        self.visibility = visibility
        self.sqs = boto3.client("sqs")
        self.stopping = threading.Event()

    def _stop(self, signum, frame):
        log_event("stop_requested", worker=self.name, signal=signum)
        self.stopping.set()

    def run(self):
        signal.signal(signal.SIGTERM, self._stop)
        signal.signal(signal.SIGINT, self._stop)
        log_event("worker_started", worker=self.name)
        while not self.stopping.is_set():
            resp = self.sqs.receive_message(QueueUrl=self.queue_url, MaxNumberOfMessages=1, WaitTimeSeconds=20,
                                            VisibilityTimeout=self.visibility,
                                            MessageSystemAttributeNames=["ApproximateReceiveCount"])
            for msg in resp.get("Messages", []):
                self.handle(msg)
        log_event("worker_stopped", worker=self.name)

    def handle(self, msg: dict):
        body = json.loads(msg["Body"])
        receives = int(msg.get("Attributes", {}).get("ApproximateReceiveCount", 1))
        beat = threading.Event()
        t = threading.Thread(target=self._heartbeat, args=(msg["ReceiptHandle"], beat), daemon=True)
        set_task_protection(True)
        t.start()
        try:
            self.handler(body, receives)
            self.sqs.delete_message(QueueUrl=self.queue_url, ReceiptHandle=msg["ReceiptHandle"])
        except PermanentError as e:
            log_event("job_rejected", worker=self.name, reason=str(e), key=body.get("key"))
            self.sqs.delete_message(QueueUrl=self.queue_url, ReceiptHandle=msg["ReceiptHandle"])
        except Exception:
            log_exception("job_failed_will_retry", worker=self.name, key=body.get("key"), receives=receives)
        finally:
            beat.set()
            t.join(timeout=5)
            set_task_protection(False)

    def _heartbeat(self, receipt: str, done: threading.Event):
        while not done.wait(self.visibility / 3):
            try:
                self.sqs.change_message_visibility(QueueUrl=self.queue_url, ReceiptHandle=receipt,
                                                   VisibilityTimeout=self.visibility)
            except Exception:
                log_exception("heartbeat_failed", worker=self.name)


def set_task_protection(enabled: bool, minutes: int = 120):
    """ECS task scale-in protection through the agent endpoint (no-op outside ECS)."""
    uri = os.environ.get("ECS_AGENT_URI")
    if not uri:
        return
    try:
        requests.put(f"{uri}/task-protection/v1/state",
                     json={"ProtectionEnabled": enabled, **({"ExpiresInMinutes": minutes} if enabled else {})},
                     timeout=3)
    except requests.RequestException:
        log_event("task_protection_failed", enabled=enabled)
