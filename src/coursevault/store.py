"""DynamoDB access. One table, single-table design, one partition-key namespace per user.

Every key below is prefixed with U#<user>#, so one user's queries can never return another's items.

PK                      SK                                   what
U#<u>#COURSES           COURSE#<id>                          course name, last scan
U#<u>#COURSE#<id>       FILE#<key>                           current state of one Moodle file
U#<u>#FILE#<key>        VER#<timemodified>#<sha256>          one archived version (S3 version id)
U#<u>#SCAN              <scan_id>                            one crawler run
U#<u>#WATCH             <file key>                           watch progress

GSI1 (gsi1pk, gsi1sk) lists versions by archive time: gsi1pk = "U#<u>#VERSIONS", gsi1sk = archived_at.
Accounts and invites live in accounts.py (ACCOUNT#, INVITE#).
"""
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from .log import utc_now


def _clean(item: dict) -> dict:
    return {k: (Decimal(str(v)) if isinstance(v, float) else v) for k, v in item.items() if v is not None}


class Store:
    def __init__(self, table_name: str, resource=None, user: str = ""):
        if not user:
            raise ValueError("Store needs the user whose archive it reads and writes")
        self.table = (resource or boto3.resource("dynamodb")).Table(table_name)
        self.user = user
        self.ns = f"U#{user}#"

    # ---- courses ---------------------------------------------------------
    def put_course(self, course_id: int, name: str, scan_id: str, shortname: str = "", idnumber: str = ""):
        self.table.put_item(Item={"pk": self.ns + "COURSES", "sk": f"COURSE#{course_id}", "type": "course",
                                  "course_id": course_id, "name": name, "shortname": shortname,
                                  "idnumber": idnumber, "last_scan": scan_id})

    def courses(self) -> list[dict]:
        items, kwargs = [], {"KeyConditionExpression": Key("pk").eq(self.ns + "COURSES")}
        while True:
            page = self.table.query(**kwargs)
            items += page["Items"]
            if "LastEvaluatedKey" not in page:
                return sorted(items, key=lambda c: c["name"])
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    # ---- files -----------------------------------------------------------
    def files_in_course(self, course_id: int) -> list[dict]:
        items, kwargs = [], {"KeyConditionExpression": Key("pk").eq(self.ns + f"COURSE#{course_id}") & Key("sk").begins_with("FILE#")}
        while True:
            page = self.table.query(**kwargs)
            items += page["Items"]
            if "LastEvaluatedKey" not in page:
                return items
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def get_file(self, course_id: int, key: str) -> dict | None:
        return self.table.get_item(Key={"pk": self.ns + f"COURSE#{course_id}", "sk": f"FILE#{key}"}).get("Item")

    def upsert_seen(self, remote: dict, scan_id: str, status: str):
        """Crawler: record that a file is present in Moodle (status: queued / archived / too_large)."""
        fields = {"type": "file", "course_id": remote["course_id"], "course_name": remote["course_name"],
                  "section": remote["section"], "module_name": remote["module_name"],
                  "module_type": remote["module_type"], "filename": remote["filename"],
                  "filepath": remote["filepath"], "mimetype": remote["mimetype"], "remote_size": remote["filesize"],
                  "remote_modified": remote["timemodified"], "last_seen": scan_id, "status": status,
                  "file_key": remote["key"], "owner": self.user}
        sets = [f"#{k}=:{k}" for k in fields] + ["#first_seen=if_not_exists(#first_seen, :now)"]
        self.table.update_item(
            Key={"pk": self.ns + f"COURSE#{remote['course_id']}", "sk": f"FILE#{remote['key']}"},
            UpdateExpression="SET " + ", ".join(sets),
            ExpressionAttributeNames={**{f"#{k}": k for k in fields}, "#first_seen": "first_seen"},
            ExpressionAttributeValues={**{f":{k}": v for k, v in fields.items()}, ":now": utc_now()},
        )

    def mark_removed(self, course_id: int, key: str, scan_id: str):
        self.table.update_item(Key={"pk": self.ns + f"COURSE#{course_id}", "sk": f"FILE#{key}"},
                               UpdateExpression="SET #st=:r, removed_in=:scan",
                               ExpressionAttributeNames={"#st": "status"},
                               ExpressionAttributeValues={":r": "removed", ":scan": scan_id})

    def set_current(self, course_id: int, key: str, **fields):
        names = {f"#{k}": k for k in fields}
        values = {f":{k}": v for k, v in _clean(fields).items()}
        expr = "SET " + ", ".join(f"#{k}=:{k}" for k in fields if f":{k}" in values)
        self.table.update_item(Key={"pk": self.ns + f"COURSE#{course_id}", "sk": f"FILE#{key}"},
                               UpdateExpression=expr,
                               ExpressionAttributeNames={k: v for k, v in names.items() if f":{v}" in values},
                               ExpressionAttributeValues=values)

    # ---- versions --------------------------------------------------------
    def add_version(self, key: str, timemodified: int, sha256: str, **fields) -> bool:
        """Idempotent commit. False if this exact version was already recorded (duplicate delivery)."""
        item = _clean({"pk": self.ns + f"FILE#{key}", "sk": f"VER#{timemodified:012d}#{sha256}", "type": "version",
                       "file_key": key, "sha256": sha256, "timemodified": timemodified,
                       "gsi1pk": self.ns + "VERSIONS", "gsi1sk": fields.get("archived_at") or utc_now(), **fields})
        try:
            self.table.put_item(Item=item, ConditionExpression="attribute_not_exists(pk)")
            return True
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise

    def versions(self, key: str) -> list[dict]:
        return self.table.query(KeyConditionExpression=Key("pk").eq(self.ns + f"FILE#{key}"), ScanIndexForward=False)["Items"]

    def recent_versions(self, limit: int = 50) -> list[dict]:
        return self.table.query(IndexName="gsi1", KeyConditionExpression=Key("gsi1pk").eq(self.ns + "VERSIONS"),
                                ScanIndexForward=False, Limit=limit)["Items"]

    def update_version(self, key: str, sk: str, **fields):
        values = {f":{k}": v for k, v in _clean(fields).items()}
        self.table.update_item(Key={"pk": self.ns + f"FILE#{key}", "sk": sk},
                               UpdateExpression="SET " + ", ".join(f"#{k}=:{k}" for k in fields),
                               ExpressionAttributeNames={f"#{k}": k for k in fields},
                               ExpressionAttributeValues=values)

    # ---- scans -----------------------------------------------------------
    def put_scan(self, scan_id: str, **fields):
        self.table.put_item(Item=_clean({"pk": self.ns + "SCAN", "sk": scan_id, "type": "scan", **fields}))

    def scans(self, limit: int = 20) -> list[dict]:
        return self.table.query(KeyConditionExpression=Key("pk").eq(self.ns + "SCAN"), ScanIndexForward=False, Limit=limit)["Items"]

    def search(self, text: str, limit: int = 100) -> list[dict]:
        """Name or extracted-PDF-text match across this user's courses (one Query per course, no table scan)."""
        needle = text.lower()
        hits = []
        for c in self.courses():
            for f in self.files_in_course(int(c["course_id"])):
                if needle in f.get("name_lc", "") or needle in f.get("search_text", ""):
                    hits.append(f)
                    if len(hits) >= limit:
                        return hits
        return hits

    # ---- watch progress (streaming service) -----------------------------
    def save_progress(self, user: str, file_key: str, position: float, duration: float | None, **fields):
        item = {"pk": self.ns + "WATCH", "sk": file_key, "type": "watch", "position": position,
                "duration": duration, "updated_at": utc_now(), **fields}
        self.table.put_item(Item=_clean(item))

    def get_progress(self, user: str, file_key: str) -> dict | None:
        return self.table.get_item(Key={"pk": self.ns + "WATCH", "sk": file_key}).get("Item")

    def continue_watching(self, user: str, limit: int = 10) -> list[dict]:
        items = self.table.query(KeyConditionExpression=Key("pk").eq(self.ns + "WATCH"))["Items"]
        items = [i for i in items if not i.get("duration") or float(i["position"]) < 0.95 * float(i["duration"])]
        return sorted(items, key=lambda i: i["updated_at"], reverse=True)[:limit]
