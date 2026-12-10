from fastapi.testclient import TestClient

from coursevault.accounts import AccountError, Accounts, TokenVault, parse_lms_key
from coursevault.store import Store
from coursevault.web import app as web

from conftest import FakeLms, login

ALICE_KEY = "0123456789abcdef0123456789abcdef"
BOB_KEY = "fedcba9876543210fedcba9876543210"


def setup(aws, monkeypatch):
    accounts = Accounts("coursevault", aws["ddb"])
    vault = TokenVault(client=aws["sm"])
    web.app.dependency_overrides[web.get_accounts] = lambda: accounts
    web.app.dependency_overrides[web.get_vault] = lambda: vault
    web.app.dependency_overrides.pop(web.get_store, None)
    monkeypatch.setattr(web, "make_moodle", FakeLms)
    monkeypatch.setattr(web, "get_accounts", lambda: accounts)
    import boto3
    monkeypatch.setattr(boto3, "resource", lambda *a, **k: aws["ddb"])
    return accounts, vault


def seed(store: Store):
    store.put_course(1, "Cloud computing", "scan-1")
    store.upsert_seen({"course_id": 1, "key": "1:5:/a.pdf", "course_name": "Cloud computing", "section": "W1",
                       "module_name": "Slides", "module_type": "resource", "filename": "a.pdf", "filepath": "/",
                       "mimetype": "application/pdf", "filesize": 3, "timemodified": 1}, "scan-1", "archived")
    store.set_current(1, "1:5:/a.pdf", name_lc="a.pdf")
    store.add_version("1:5:/a.pdf", 1, "abc", s3_key="users/m42/k", s3_version="v", size=3,
                      archived_at="2026-12-07", filename="a.pdf", course_id=1, course_name="Cloud computing",
                      change="NEW")


def test_sign_in_with_lms_browse_and_isolation(aws, monkeypatch):
    accounts, vault = setup(aws, monkeypatch)
    c = TestClient(web.app)
    assert c.get("/healthz").json() == {"ok": True}
    assert c.get("/", follow_redirects=False).headers["location"] == "/login"
    assert "launch.php" in c.get("/login").text

    # a key the LMS does not accept, then garbage, then the real one
    assert c.post("/login", data={"lms_key": "f" * 32}).status_code == 401
    assert c.post("/login", data={"lms_key": "hello"}).status_code == 400
    login(c, ALICE_KEY)
    acct = accounts.get("m42")
    assert acct["moodle_name"] == "Alice Nguyen" and acct["moodle_login"] == "2110001"
    assert vault.get("m42") == ALICE_KEY
    assert accounts.usernames() == ["m42"]

    seed(Store("coursevault", aws["ddb"], user="m42"))
    assert "a.pdf" in c.get("/").text and "Alice Nguyen" in c.get("/").text
    assert "Slides" in c.get("/course/1").text
    assert "abc" in c.get("/file", params={"course_id": 1, "key": "1:5:/a.pdf"}).text
    assert "a.pdf" in c.get("/search", params={"q": "a.p"}).text
    assert c.get("/download", params={"key": "users/m77/x"}, follow_redirects=False).status_code == 404

    # bob signs in with his own key and sees nothing of alice's
    bob = login(TestClient(web.app), BOB_KEY)
    assert "a.pdf" not in bob.get("/").text
    assert bob.get("/file", params={"course_id": 1, "key": "1:5:/a.pdf"}).status_code == 404
    assert "a.pdf" not in bob.get("/search", params={"q": "a.p"}).text

    # signing in again is the same account, not a new one
    c.post("/logout")
    assert c.get("/", follow_redirects=False).status_code == 303
    login(c, ALICE_KEY)
    assert sorted(accounts.usernames()) == ["m42", "m77"]

    # cross-site form post is refused; unlink deletes the key and signs out
    assert c.post("/scan", headers={"origin": "https://evil.example"}).status_code == 403
    c.post("/unlink")
    assert vault.get("m42") is None
    assert c.get("/", follow_redirects=False).status_code == 303


def test_account_cap(aws):
    accounts = Accounts("coursevault", aws["ddb"])
    accounts.sign_in({"userid": 1, "username": "a", "fullname": "A"}, max_users=2)
    accounts.sign_in({"userid": 2, "username": "b", "fullname": "B"}, max_users=2)
    try:
        accounts.sign_in({"userid": 3, "username": "c", "fullname": "C"}, max_users=2)
        assert False, "expected the cap"
    except AccountError as e:
        assert "limit" in str(e)
    _, created = accounts.sign_in({"userid": 1, "username": "a", "fullname": "A"}, max_users=2)
    assert not created  # existing users can still sign in when full
    assert accounts.claim_scan_slot("m1", 1000) and not accounts.claim_scan_slot("m1", 1100)
    assert accounts.claim_scan_slot("m1", 1700)


def test_parse_launch_address():
    import base64
    import hashlib
    site, passport = "https://lms.hcmut.edu.vn", "abcd1234"
    sig = hashlib.md5((site + passport).encode()).hexdigest()
    url = "moodlemobile://token=" + base64.b64encode(f"{sig}:::{ALICE_KEY}:::private".encode()).decode()
    assert parse_lms_key(url, site, passport) == ALICE_KEY
    assert parse_lms_key(ALICE_KEY) == ALICE_KEY
    try:
        parse_lms_key(url, site, "other")
        assert False
    except AccountError:
        pass


def test_scan_now_failure_is_friendly(aws, monkeypatch):
    accounts, _ = setup(aws, monkeypatch)
    c = login(TestClient(web.app), ALICE_KEY)

    class Ecs:
        calls = []

        def run_task(self, **kw):
            Ecs.calls.append(kw)
            if len(Ecs.calls) == 1:
                raise RuntimeError("AccessDeniedException: not authorized to perform ecs:RunTask")
            return {"tasks": [{"taskArn": "arn:task/1"}], "failures": []}

    monkeypatch.setattr(web.boto3, "client", lambda name, *a, **k: Ecs())
    for k, v in {"ECS_CLUSTER": "c", "CRAWLER_TASK_DEF": "td", "TASK_SUBNETS": "s1", "TASK_SECURITY_GROUPS": "g"}.items():
        monkeypatch.setenv(k, v)
    r = c.post("/scan", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/?scan=error"
    assert "Could not start the scan" in c.get("/?scan=error").text
    r = c.post("/scan", follow_redirects=False)  # failure did not use up the cooldown
    assert r.headers["location"] == "/?scan=started"
    assert Ecs.calls[-1]["overrides"]["containerOverrides"][0]["environment"] == [{"name": "SCAN_USER", "value": "m42"}]
