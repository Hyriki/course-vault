"""Accounts and per-user LMS keys. Signing in IS linking BK-LMS: there are no CourseVault passwords.

The user gets their mobile-app key from the LMS (HCMUT CAS login happens on the LMS, never here) and
pastes it. We call core_webservice_get_site_info with it: the Moodle user id that the LMS reports for
that key is the account. Whoever holds a valid key is that LMS user, exactly as for the Moodle app.

PK                      SK          what
ACCOUNT#<username>      PROFILE     Moodle user id, name, flags   (username = "m<moodle user id>")
ACCOUNTS                <username>  index item so the crawler can list accounts without a table scan
ACCOUNTS                #COUNT      number of accounts, for the sign-up cap

Each user's key is one Secrets Manager secret, coursevault/users/<username>, which only the web
(write) and the crawler and downloader (read) task roles can touch. It never goes into DynamoDB.
"""
import base64
import hashlib
import hmac
import json
import re
import urllib.parse

import boto3
from botocore.exceptions import ClientError

from .log import utc_now

class AccountError(ValueError):
    pass


class Accounts:
    def __init__(self, table_name: str, resource=None):
        self.ddb = resource or boto3.resource("dynamodb")
        self.table = self.ddb.Table(table_name)
        self.table_name = table_name

    # ---- sign in ---------------------------------------------------------
    @staticmethod
    def username_for(moodle_userid: int) -> str:
        return f"m{int(moodle_userid)}"

    def sign_in(self, info: dict, max_users: int = 0) -> tuple[dict, bool]:
        """Get or create the account for the LMS user in `info` (from core_webservice_get_site_info).

        Returns (profile, created). New accounts are refused once `max_users` exist (0 = no cap).
        """
        username = self.username_for(info["userid"])
        fields = {"moodle_userid": int(info["userid"]), "moodle_login": str(info.get("username", "")),
                  "moodle_name": str(info.get("fullname", "")), "last_login": utc_now()}
        existing = self.get(username)
        if existing:
            self.update(username, token_invalid=None, unlinked_at=None, **fields)
            return {**existing, **fields}, False
        profile = {"pk": f"ACCOUNT#{username}", "sk": "PROFILE", "type": "account", "username": username,
                   "created_at": utc_now(), **fields}
        count_update = {"TableName": self.table_name, "Key": {"pk": "ACCOUNTS", "sk": "#COUNT"},
                        "UpdateExpression": "ADD n :one", "ExpressionAttributeValues": {":one": 1}}
        if max_users:
            count_update["ConditionExpression"] = "attribute_not_exists(n) OR n < :max"
            count_update["ExpressionAttributeValues"][":max"] = max_users
        try:
            self.ddb.meta.client.transact_write_items(TransactItems=[
                {"Update": count_update},
                {"Put": {"TableName": self.table_name, "Item": profile, "ConditionExpression": "attribute_not_exists(pk)"}},
                {"Put": {"TableName": self.table_name,
                         "Item": {"pk": "ACCOUNTS", "sk": username, "type": "account_index", "created_at": profile["created_at"]}}},
            ])
        except ClientError as e:
            if e.response["Error"]["Code"] != "TransactionCanceledException":
                raise
            reasons = [r.get("Code") for r in e.response.get("CancellationReasons", [])]
            if reasons and reasons[0] == "ConditionalCheckFailed":
                raise AccountError("CourseVault is full right now (account limit reached). Ask the person who runs it.")
            return self.get(username), False  # created by a parallel sign-in
        return profile, True

    def get(self, username: str) -> dict | None:
        return self.table.get_item(Key={"pk": f"ACCOUNT#{username}", "sk": "PROFILE"}).get("Item")

    def usernames(self) -> list[str]:
        from boto3.dynamodb.conditions import Key
        items, kwargs = [], {"KeyConditionExpression": Key("pk").eq("ACCOUNTS")}
        while True:
            page = self.table.query(**kwargs)
            items += page["Items"]
            if "LastEvaluatedKey" not in page:
                return [i["sk"] for i in items if not i["sk"].startswith("#")]
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def update(self, username: str, **fields):
        names = {f"#{k}": k for k in fields}
        sets = [f"#{k}=:{k}" for k, v in fields.items() if v is not None]
        removes = [f"#{k}" for k, v in fields.items() if v is None]
        expr = ("SET " + ", ".join(sets) if sets else "") + (" REMOVE " + ", ".join(removes) if removes else "")
        kwargs = {"Key": {"pk": f"ACCOUNT#{username}", "sk": "PROFILE"}, "UpdateExpression": expr.strip(),
                  "ExpressionAttributeNames": names}
        values = {f":{k}": v for k, v in fields.items() if v is not None}
        if values:
            kwargs["ExpressionAttributeValues"] = values
        self.table.update_item(**kwargs)

    def claim_scan_slot(self, username: str, now_epoch: int, cooldown: int = 600) -> bool:
        """At most one manual scan per user per `cooldown` seconds (each one starts a Fargate task)."""
        try:
            self.table.update_item(Key={"pk": f"ACCOUNT#{username}", "sk": "PROFILE"},
                                   UpdateExpression="SET last_scan_request = :now",
                                   ConditionExpression="attribute_not_exists(last_scan_request) OR last_scan_request < :since",
                                   ExpressionAttributeValues={":now": now_epoch, ":since": now_epoch - cooldown})
            return True
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise


class TokenVault:
    """One Secrets Manager secret per user. The key is never logged, stored in DynamoDB or shown again."""

    def __init__(self, prefix: str = "coursevault/users/", client=None):
        self.prefix = prefix
        self.sm = client or boto3.client("secretsmanager")

    def _id(self, username: str) -> str:
        return self.prefix + username

    def put(self, username: str, token: str, moodle_userid: int):
        value = json.dumps({"token": token, "userid": moodle_userid})
        try:
            self.sm.put_secret_value(SecretId=self._id(username), SecretString=value)
        except ClientError as e:
            if e.response["Error"]["Code"] != "ResourceNotFoundException":
                raise
            self.sm.create_secret(Name=self._id(username), SecretString=value,
                                  Tags=[{"Key": "app", "Value": "coursevault"}])

    def get(self, username: str) -> str | None:
        try:
            raw = self.sm.get_secret_value(SecretId=self._id(username))["SecretString"]
        except ClientError as e:
            if e.response["Error"]["Code"] in ("ResourceNotFoundException", "InvalidRequestException"):
                return None
            raise
        return json.loads(raw)["token"]

    def delete(self, username: str):
        try:
            self.sm.delete_secret(SecretId=self._id(username), ForceDeleteWithoutRecovery=True)
        except ClientError as e:
            if e.response["Error"]["Code"] != "ResourceNotFoundException":
                raise


def parse_lms_key(text: str, site_url: str = "", passport: str = "") -> str:
    """Accept either the bare web-service key or the whole moodlemobile://token=... address.

    The launch address decodes to "<signature>:::<token>[:::<private token>]", where the signature is
    md5(site url + passport). That is not a secret, so it only proves the address came from the link
    this page just issued (no stale or mixed-up pastes). Identity comes from asking the LMS who the
    key belongs to (core_webservice_get_site_info), never from anything the browser sends.
    The private token, if present, is dropped and never stored.
    """
    text = text.strip()
    if re.fullmatch(r"[0-9a-f]{32}", text):
        return text
    m = re.search(r"token=([A-Za-z0-9+/=%]+)", text)
    if not m:
        raise AccountError("That does not look like an LMS key or a moodlemobile://token=... address")
    try:
        decoded = base64.b64decode(urllib.parse.unquote(m.group(1))).decode()
        parts = decoded.split(":::")
        signature, token = parts[0], parts[1]
    except (ValueError, IndexError, UnicodeDecodeError):
        raise AccountError("Could not decode that address. Copy the whole moodlemobile://token=... text.")
    if site_url and passport:
        expected = hashlib.md5((site_url.rstrip("/") + passport).encode()).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise AccountError("That address came from a different link. Open the link on this page and try again.")
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        raise AccountError("Decoded value is not a Moodle key")
    return token
