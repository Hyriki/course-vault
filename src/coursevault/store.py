"""DynamoDB access. One table, single-table design.

PK                      SK                                   what
COURSE#<id>             META                                 course name, last scan
COURSE#<id>             FILE#<key>                           current state of one Moodle file
FILE#<key>              VER#<timemodified>#<sha256>          one archived version (S3 version id)
SCAN                    <scan_id>                            one crawler run

GSI1 (gsi1pk, gsi1sk) lists versions by archive time: gsi1pk = "VERSIONS", gsi1sk = archived_at.
"""
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from .log import utc_now


def _clean(item: dict) -> dict:
    return {k: (Decimal(str(v)) if isinstance(v, float) else v) for k, v in item.items() if v is not None}


class Store:
    def __init__(self, table_name: str, resource=None):
        self.table = (resource or boto3.resource("dynamodb")).Table(table_name)

    # ---- courses ---------------------------------------------------------
    def put_course(self, course_id: int, name: str, scan_id: str):
        self.table.put_item(Item={"pk": f"COURSE#{course_id}", "sk": "META", "type": "course",
                                  "course_id": course_id, "name": name, "last_scan": scan_id})

    def courses(self) -> list[dict]:
        items, kwargs = [], {"FilterExpression": boto3.dynamodb.conditions.Attr("type").eq("course")}
        while True:
            page = self.table.scan(**kwargs)
            items += page["Items"]
            if "LastEvaluatedKey" not in page:
                return sorted(items, key=lambda c: c["name"])
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    # ---- files -----------------------------------------------------------
    def files_in_course(self, course_id: int) -> list[dict]:
        items, kwargs = [], {"KeyConditionExpression": Key("pk").eq(f"COURSE#{course_id}") & Key("sk").begins_with("FILE#")}
        while True:
            page = self.table.query(**kwargs)
            items += page["Items"]
            if "LastEvaluatedKey" not in page:
                return items
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def get_file(self, course_id: int, key: str) -> dict | None:
        return self.table.get_item(Key={"pk": f"COURSE#{course_id}", "sk": f"FILE#{key}"}).get("Item")

    def upsert_seen(self, remote: dict, scan_id: str, status: str):
        """Crawler: record that a file is present in Moodle (status: queued / archived / too_large)."""
        fields = {"type": "file", "course_id": remote["course_id"], "course_name": remote["course_name"],
                  "section": remote["section"], "module_name": remote["module_name"],
                  "module_type": remote["module_type"], "filename": remote["filename"],
                  "filepath": remote["filepath"], "mimetype": remote["mimetype"], "remote_size": remote["filesize"],
                  "remote_modified": remote["timemodified"], "last_seen": scan_id, "status": status,
                  "file_key": remote["key"]}
        sets = [f"#{k}=:{k}" for k in fields] + ["#first_seen=if_not_exists(#first_seen, :now)"]
        self.table.update_item(
            Key={"pk": f"COURSE#{remote['course_id']}", "sk": f"FILE#{remote['key']}"},
            UpdateExpression="SET " + ", ".join(sets),
            ExpressionAttributeNames={**{f"#{k}": k for k in fields}, "#first_seen": "first_seen"},
            ExpressionAttributeValues={**{f":{k}": v for k, v in fields.items()}, ":now": utc_now()},
        )

    def mark_removed(self, course_id: int, key: str, scan_id: str):
        self.table.update_item(Key={"pk": f"COURSE#{course_id}", "sk": f"FILE#{key}"},
                               UpdateExpression="SET #st=:r, removed_in=:scan",
                               ExpressionAttributeNames={"#st": "status"},
                               ExpressionAttributeValues={":r": "removed", ":scan": scan_id})

    def set_current(self, course_id: int, key: str, **fields):
        names = {f"#{k}": k for k in fields}
        values = {f":{k}": v for k, v in _clean(fields).items()}
        expr = "SET " + ", ".join(f"#{k}=:{k}" for k in fields if f":{k}" in values)
        self.table.update_item(Key={"pk": f"COURSE#{course_id}", "sk": f"FILE#{key}"},
                               UpdateExpression=expr,
                               ExpressionAttributeNames={k: v for k, v in names.items() if f":{v}" in values},
                               ExpressionAttributeValues=values)

    # ---- versions --------------------------------------------------------
    def add_version(self, key: str, timemodified: int, sha256: str, **fields) -> bool:
        """Idempotent commit. False if this exact version was already recorded (duplicate delivery)."""
        item = _clean({"pk": f"FILE#{key}", "sk": f"VER#{timemodified:012d}#{sha256}", "type": "version",
                       "file_key": key, "sha256": sha256, "timemodified": timemodified,
                       "gsi1pk": "VERSIONS", "gsi1sk": fields.get("archived_at") or utc_now(), **fields})
        try:
            self.table.put_item(Item=item, ConditionExpression="attribute_not_exists(pk)")
            return True
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise

    def versions(self, key: str) -> list[dict]:
        return self.table.query(KeyConditionExpression=Key("pk").eq(f"FILE#{key}"), ScanIndexForward=False)["Items"]

    def recent_versions(self, limit: int = 50) -> list[dict]:
        return self.table.query(IndexName="gsi1", KeyConditionExpression=Key("gsi1pk").eq("VERSIONS"),
                                ScanIndexForward=False, Limit=limit)["Items"]

    def update_version(self, key: str, sk: str, **fields):
        values = {f":{k}": v for k, v in _clean(fields).items()}
        self.table.update_item(Key={"pk": f"FILE#{key}", "sk": sk},
                               UpdateExpression="SET " + ", ".join(f"#{k}=:{k}" for k in fields),
                               ExpressionAttributeNames={f"#{k}": k for k in fields},
                               ExpressionAttributeValues=values)

    # ---- scans -----------------------------------------------------------
    def put_scan(self, scan_id: str, **fields):
        self.table.put_item(Item=_clean({"pk": "SCAN", "sk": scan_id, "type": "scan", **fields}))

    def scans(self, limit: int = 20) -> list[dict]:
        return self.table.query(KeyConditionExpression=Key("pk").eq("SCAN"), ScanIndexForward=False, Limit=limit)["Items"]

    def search(self, text: str, limit: int = 100) -> list[dict]:
        """Personal-scale search: scan file items whose name or extracted text contains the words."""
        from boto3.dynamodb.conditions import Attr
        needle = text.lower()
        cond = Attr("type").eq("file") & (Attr("name_lc").contains(needle) | Attr("search_text").contains(needle))
        items, kwargs = [], {"FilterExpression": cond}
        while len(items) < limit:
            page = self.table.scan(**kwargs)
            items += page["Items"]
            if "LastEvaluatedKey" not in page:
                break
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
        return items[:limit]

    # ---- watch progress (streaming service) -----------------------------
    def save_progress(self, user: str, file_key: str, position: float, duration: float | None, **fields):
        item = {"pk": f"WATCH#{user}", "sk": file_key, "type": "watch", "position": position,
                "duration": duration, "updated_at": utc_now(), **fields}
        self.table.put_item(Item=_clean(item))

    def get_progress(self, user: str, file_key: str) -> dict | None:
        return self.table.get_item(Key={"pk": f"WATCH#{user}", "sk": file_key}).get("Item")

    def continue_watching(self, user: str, limit: int = 10) -> list[dict]:
        items = self.table.query(KeyConditionExpression=Key("pk").eq(f"WATCH#{user}"))["Items"]
        items = [i for i in items if not i.get("duration") or float(i["position"]) < 0.95 * float(i["duration"])]
        return sorted(items, key=lambda i: i["updated_at"], reverse=True)[:limit]
