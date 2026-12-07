"""One-line JSON logs, so CloudWatch Logs Insights can query every field."""
import json
import logging
import sys
from datetime import datetime, timezone

logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
_log = logging.getLogger("coursevault")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def log_event(event: str, **fields) -> None:
    fields["event"] = event
    fields.setdefault("ts", utc_now())
    _log.info(json.dumps(fields, sort_keys=True, default=str))


def log_exception(event: str, **fields) -> None:
    _log.exception(json.dumps({"event": event, "ts": utc_now(), **fields}, default=str))
