"""Settings come from environment variables set in the ECS task definitions."""
import os
from dataclasses import dataclass, field
from functools import lru_cache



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
    # Each user's LMS key is the secret <prefix><username>.
    user_secret_prefix: str = field(default_factory=lambda: _env("USER_SECRET_PREFIX", "coursevault/users/"))
    # Who gets the per-file "new file" emails on the SNS topic (the person who deployed it).
    # Cost guard for open sign-up: no new accounts after this many (0 = no limit).
    max_users: int = field(default_factory=lambda: int(_env("MAX_USERS", "50")))
    admin_user: str = field(default_factory=lambda: _env("ADMIN_USER", ""))
    # Skip files larger than this (bytes). Lecture videos can be several GB.
    max_file_bytes: int = field(default_factory=lambda: int(_env("MAX_FILE_BYTES", str(5 * 1024**3))))
    # Only archive courses whose full name matches this regex (empty = all).
    course_filter: str = field(default_factory=lambda: _env("COURSE_FILTER", ""))
    request_interval: float = field(default_factory=lambda: float(_env("REQUEST_INTERVAL", "0.5")))
    work_dir: str = field(default_factory=lambda: _env("WORK_DIR", "/tmp/coursevault"))


@lru_cache(maxsize=1)
def settings() -> Settings:
    return Settings()


def user_token(username: str, s: Settings | None = None) -> str | None:
    """A user's LMS key: MOODLE_TOKEN for local runs, otherwise that user's Secrets Manager secret."""
    if os.environ.get("MOODLE_TOKEN"):
        return os.environ["MOODLE_TOKEN"]
    from .accounts import TokenVault
    return TokenVault((s or settings()).user_secret_prefix).get(username)
