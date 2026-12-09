"""Accounts, invite codes and per-user LMS keys.

PK                      SK          what
ACCOUNT#<username>      PROFILE     password hash, linked Moodle user, flags
ACCOUNTS                <username>  index item so the crawler can list accounts without a table scan
INVITE#<code>           META        invite code with uses left

Passwords are hashed with scrypt (stdlib). LMS keys never go into DynamoDB: each user's key is one
Secrets Manager secret, coursevault/users/<username>, which only the web (write) and the crawler and
downloader (read) task roles can touch.
"""
import base64
import hashlib
import hmac
import json
import re
import secrets
import urllib.parse

import boto3
from botocore.exceptions import ClientError

from .log import utc_now

USERNAME_RE = re.compile(r"^[a-z0-9_]{3,32}$")
_SCRYPT = {"n": 2**14, "r": 8, "p": 1, "dklen": 32}


class AccountError(ValueError):
    pass


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(dk).decode()


def check_password(password: str, stored: str) -> bool:
    try:
        _, salt, dk = stored.split("$")
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), **_SCRYPT)
        return hmac.compare_digest(got, base64.b64decode(dk))
    except (ValueError, TypeError):
        return False


class Accounts:
    def __init__(self, table_name: str, resource=None):
        self.ddb = resource or boto3.resource("dynamodb")
        self.table = self.ddb.Table(table_name)
        self.table_name = table_name

    # ---- invites ---------------------------------------------------------
    def create_invite(self, uses: int = 1, note: str = "", code: str | None = None) -> str:
        code = code or secrets.token_urlsafe(9)
        self.table.put_item(Item={"pk": f"INVITE#{code}", "sk": "META", "type": "invite", "uses_left": uses,
                                  "note": note, "created_at": utc_now()})
        return code

    # ---- accounts --------------------------------------------------------
    def sign_up(self, username: str, password: str, invite: str) -> dict:
        username = username.strip().lower()
        if not USERNAME_RE.match(username):
            raise AccountError("Username: 3-32 characters, lowercase letters, digits or _")
        if len(password) < 10:
            raise AccountError("Password: at least 10 characters")
        now = utc_now()
        profile = {"pk": f"ACCOUNT#{username}", "sk": "PROFILE", "type": "account", "username": username,
                   "password": hash_password(password), "created_at": now, "invite": invite}
        client = self.ddb.meta.client
        try:
            # One transaction: the invite must have a use left, and the username must be free.
            client.transact_write_items(TransactItems=[
                {"Update": {"TableName": self.table_name, "Key": {"pk": f"INVITE#{invite}", "sk": "META"},
                            "UpdateExpression": "SET uses_left = uses_left - :one",
                            "ConditionExpression": "uses_left >= :one", "ExpressionAttributeValues": {":one": 1}}},
                {"Put": {"TableName": self.table_name, "Item": profile,
                         "ConditionExpression": "attribute_not_exists(pk)"}},
                {"Put": {"TableName": self.table_name,
                         "Item": {"pk": "ACCOUNTS", "sk": username, "type": "account_index", "created_at": now}}},
            ])
        except ClientError as e:
            if e.response["Error"]["Code"] == "TransactionCanceledException":
                reasons = [r.get("Code") for r in e.response.get("CancellationReasons", [])]
                if reasons and reasons[0] == "ConditionalCheckFailed":
                    raise AccountError("That invite code is not valid or has been used up")
                raise AccountError("That username is taken")
            raise
        return profile

    def get(self, username: str) -> dict | None:
        return self.table.get_item(Key={"pk": f"ACCOUNT#{username}", "sk": "PROFILE"}).get("Item")

    def authenticate(self, username: str, password: str) -> dict | None:
        acct = self.get(username.strip().lower())
        if acct and check_password(password, acct["password"]):
            return acct
        hash_password(password)  # same work either way, so timing does not reveal which usernames exist
        return None

    def usernames(self) -> list[str]:
        from boto3.dynamodb.conditions import Key
        items, kwargs = [], {"KeyConditionExpression": Key("pk").eq("ACCOUNTS")}
        while True:
            page = self.table.query(**kwargs)
            items += page["Items"]
            if "LastEvaluatedKey" not in page:
                return [i["sk"] for i in items]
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
    md5(site url + passport). When we know the passport we issued, we check it, so a pasted address
    has to come from the link this page just gave the user.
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
