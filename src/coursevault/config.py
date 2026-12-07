"""Settings come from environment variables set in the ECS task definitions."""
import json
import os
from dataclasses import dataclass, field
from functools import lru_cache

import boto3


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None:
        raise RuntimeError(f"Missing environment variable {name}")
    return value


@dataclass(frozen=True)
class Settings:
    moodle_url: str = field(default_factory=lambda: _env("MOODLE_URL", "https://lms.hcmut.edu.vn").rstrip("/"))
    table: str = field(default_factory=lambda: _env("TABLE_NAME", "coursevault"))
    bucket: str = field(default_factory=lambda: _env("ARCHIVE_BUCKET", ""))
    download_queue_url: str = field(default_factory=lambda: _env("DOWNLOAD_QUEUE_URL", ""))
    process_queue_url: str = field(default_factory=lambda: _env("PROCESS_QUEUE_URL", ""))
    topic_arn: str = field(default_factory=lambda: _env("TOPIC_ARN", ""))
    secret_id: str = field(default_factory=lambda: _env("MOODLE_SECRET_ID", "coursevault/moodle"))
    # Skip files larger than this (bytes). Lecture videos can be several GB.
    max_file_bytes: int = field(default_factory=lambda: int(_env("MAX_FILE_BYTES", str(5 * 1024**3))))
    # Only archive courses whose full name matches this regex (empty = all).
    course_filter: str = field(default_factory=lambda: _env("COURSE_FILTER", ""))
    request_interval: float = field(default_factory=lambda: float(_env("REQUEST_INTERVAL", "0.5")))
    work_dir: str = field(default_factory=lambda: _env("WORK_DIR", "/tmp/coursevault"))


@lru_cache(maxsize=1)
def settings() -> Settings:
    return Settings()


def moodle_token(s: Settings | None = None) -> str:
    """Token from MOODLE_TOKEN (local runs) or Secrets Manager (on AWS).

    ECS can also inject the secret as MOODLE_TOKEN through the task definition's
    `secrets` block, which is what the Terraform here does.
    """
    if os.environ.get("MOODLE_TOKEN"):
        return os.environ["MOODLE_TOKEN"]
    s = s or settings()
    raw = boto3.client("secretsmanager").get_secret_value(SecretId=s.secret_id)["SecretString"]
    try:
        return json.loads(raw)["token"]
    except (ValueError, KeyError):
        return raw.strip()
