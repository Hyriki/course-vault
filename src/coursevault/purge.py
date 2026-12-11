"""Delete one user's whole archive: S3 objects (every version), DynamoDB items, the account and the LMS key.

Used by the "Delete my archive" button (web service) and by the admin command
`./coursevault delete-user m<id>`, which runs this module as a one-off task with the web task's role:

    python -m coursevault.purge m35223

Order matters: the LMS key and the account go first, so a scheduled scan or a queued download
that starts afterwards finds no key and stops instead of writing new data for a deleted user.
"""
import re
import sys

import boto3
from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError

from .accounts import TokenVault
from .config import settings
from .log import log_event

USERNAME = re.compile(r"^m\d+$")


def purge_user(username: str, table_name: str, bucket: str, vault: TokenVault,
               ddb=None, s3=None) -> dict:
    """Remove everything CourseVault holds for `username`. Safe to run again (it only deletes what is left)."""
    if not USERNAME.match(username or ""):
        raise ValueError(f"not a CourseVault username: {username!r}")
    ddb = ddb or boto3.resource("dynamodb")
    s3 = s3 or boto3.client("s3")
    table = ddb.Table(table_name)

    vault.delete(username)
    account = _delete_account(ddb, table_name, username)
    items = _delete_items(table, f"U#{username}#")
    objects = _delete_objects(s3, bucket, f"users/{username}/")
    result = {"user": username, "account": account, "items": items, "objects": objects}
    log_event("user_purged", **result)
    return result


def _delete_account(ddb, table_name: str, username: str) -> bool:
    """Profile + index item out, account counter down by one, in one transaction (only if it exists)."""
    try:
        ddb.meta.client.transact_write_items(TransactItems=[
            {"Delete": {"TableName": table_name, "Key": {"pk": f"ACCOUNT#{username}", "sk": "PROFILE"},
                        "ConditionExpression": "attribute_exists(pk)"}},
            {"Delete": {"TableName": table_name, "Key": {"pk": "ACCOUNTS", "sk": username}}},
            {"Update": {"TableName": table_name, "Key": {"pk": "ACCOUNTS", "sk": "#COUNT"},
                        "UpdateExpression": "ADD n :minus", "ExpressionAttributeValues": {":minus": -1}}},
        ])
        return True
    except ClientError as e:
        if e.response["Error"]["Code"] != "TransactionCanceledException":
            raise
        # No profile (already deleted): still drop a leftover index item.
        ddb.Table(table_name).delete_item(Key={"pk": "ACCOUNTS", "sk": username})
        return False


def _delete_items(table, prefix: str) -> int:
    """Every item whose partition key starts with the user's namespace. A filtered Scan: the per-user
    partitions (one per course and per file) cannot be listed any other way, and this runs rarely."""
    count, kwargs = 0, {"FilterExpression": Attr("pk").begins_with(prefix), "ProjectionExpression": "pk, sk"}
    with table.batch_writer() as batch:
        while True:
            page = table.scan(**kwargs)
            for item in page["Items"]:
                batch.delete_item(Key={"pk": item["pk"], "sk": item["sk"]})
                count += 1
            if "LastEvaluatedKey" not in page:
                return count
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _delete_objects(s3, bucket: str, prefix: str) -> int:
    """All versions and delete markers under the prefix, so nothing is left billing in the versioned bucket."""
    count = 0
    for page in s3.get_paginator("list_object_versions").paginate(Bucket=bucket, Prefix=prefix):
        keys = [{"Key": v["Key"], "VersionId": v["VersionId"]}
                for v in page.get("Versions", []) + page.get("DeleteMarkers", [])]
        for i in range(0, len(keys), 1000):
            chunk = keys[i:i + 1000]
            resp = s3.delete_objects(Bucket=bucket, Delete={"Objects": chunk, "Quiet": True})
            if resp.get("Errors"):
                raise RuntimeError(f"S3 could not delete {len(resp['Errors'])} objects, e.g. {resp['Errors'][0]}")
            count += len(chunk)
    return count


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: python -m coursevault.purge m<LMS user id>", file=sys.stderr)
        return 2
    s = settings()
    result = purge_user(argv[0], s.table, s.bucket, TokenVault(s.user_secret_prefix))
    print(f"Deleted {result['user']}: account={'yes' if result['account'] else 'not found'}, "
          f"{result['items']} database items, {result['objects']} S3 object versions.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
