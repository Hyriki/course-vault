"""Decide what changed between Moodle and what we already archived. Pure function, easy to test."""
from dataclasses import dataclass, field


@dataclass
class Plan:
    new: list = field(default_factory=list)        # never seen before
    changed: list = field(default_factory=list)    # same Moodle file, different timemodified or size
    unchanged: list = field(default_factory=list)
    removed: list = field(default_factory=list)    # keys we have but Moodle no longer lists
    skipped: list = field(default_factory=list)    # too large


def plan_course(remote_files: list, stored: list[dict], max_bytes: int) -> Plan:
    plan = Plan()
    by_key = {item["file_key"]: item for item in stored if item.get("type") == "file"}
    seen = set()
    for f in remote_files:
        seen.add(f.key)
        old = by_key.get(f.key)
        if f.filesize > max_bytes:
            plan.skipped.append(f)
        elif old is None or not old.get("current_sha256"):
            # Never archived (or a previous download never finished).
            plan.new.append(f) if old is None else plan.changed.append(f)
        elif int(old.get("archived_modified", -1)) != f.timemodified or int(old.get("archived_remote_size", -1)) != f.filesize:
            plan.changed.append(f)
        else:
            plan.unchanged.append(f)
    for key, item in by_key.items():
        if key not in seen and item.get("status") != "removed":
            plan.removed.append(item)
    return plan
