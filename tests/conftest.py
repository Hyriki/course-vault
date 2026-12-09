import json
import os
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

os.environ.setdefault("AWS_DEFAULT_REGION", "ap-southeast-2")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("COURSEVAULT_DEV", "1")   # dev session secret
os.environ.setdefault("COOKIE_SECURE", "0")     # TestClient talks plain http

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def contents():
    return json.loads((FIXTURES / "course_contents.json").read_text())


@pytest.fixture
def aws():
    with mock_aws():
        ddb = boto3.resource("dynamodb")
        ddb.create_table(
            TableName="coursevault", BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n in ("pk", "sk", "gsi1pk", "gsi1sk")],
            GlobalSecondaryIndexes=[{"IndexName": "gsi1", "Projection": {"ProjectionType": "ALL"}, "KeySchema": [
                {"AttributeName": "gsi1pk", "KeyType": "HASH"}, {"AttributeName": "gsi1sk", "KeyType": "RANGE"}]}])
        s3 = boto3.client("s3")
        s3.create_bucket(Bucket="archive", CreateBucketConfiguration={"LocationConstraint": "ap-southeast-2"})
        s3.put_bucket_versioning(Bucket="archive", VersioningConfiguration={"Status": "Enabled"})
        sqs = boto3.client("sqs")
        dl = sqs.create_queue(QueueName="download")["QueueUrl"]
        pr = sqs.create_queue(QueueName="process")["QueueUrl"]
        sm = boto3.client("secretsmanager")
        yield {"ddb": ddb, "s3": s3, "sqs": sqs, "download": dl, "process": pr, "sm": sm}


KEYS = {"0123456789abcdef0123456789abcdef": {"userid": 42, "username": "2110001", "fullname": "Alice Nguyen"},
        "fedcba9876543210fedcba9876543210": {"userid": 77, "username": "2110002", "fullname": "Bob Tran"}}


class FakeLms:
    """Stands in for Moodle(...) in the web app: site_info answers only for known keys."""

    def __init__(self, token):
        from coursevault.moodle import TokenInvalid
        if token not in KEYS:
            raise TokenInvalid("invalidtoken", "Invalid token")
        self.token = token

    def site_info(self):
        return KEYS[self.token]


def login(client, key="0123456789abcdef0123456789abcdef"):
    """Sign in through the real form with an LMS key. Returns the client."""
    r = client.post("/login", data={"lms_key": key}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return client


class FakeResponse:
    def __init__(self, body: bytes, status: int = 200, ctype: str = "application/octet-stream"):
        self.body, self.status_code, self.headers = body, status, {"content-type": ctype}
        self.text = body.decode(errors="replace")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)

    def iter_content(self, chunk_size):
        yield self.body


class FakeMoodle:
    """Stands in for coursevault.moodle.Moodle: courses + contents from fixtures, files from a dict."""

    def __init__(self, contents, files=None):
        self.contents_data = contents
        self.files = files or {}
        self.http = self

    def site_info(self):
        return {"userid": 7, "username": "student"}

    def courses(self, userid):
        return [{"id": 142849, "fullname": "Cloud computing (CO3141)"}]

    def files_in_course(self, course):
        from coursevault.moodle import iter_files
        return list(iter_files(course, self.contents_data))

    def download_url(self, url):
        return url

    def get(self, url, **kw):
        body = self.files.get(url.split("?")[0].rsplit("/", 1)[-1])
        return FakeResponse(body) if body is not None else FakeResponse(b"", 404)
