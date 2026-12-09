from fastapi.testclient import TestClient

from coursevault.accounts import AccountError, Accounts, TokenVault, parse_lms_key
from coursevault.store import Store
from coursevault.web import app as web

from conftest import login

KEY = "0123456789abcdef0123456789abcdef"


class FakeMoodleInfo:
    def __init__(self, token):
        if token != KEY:
            from coursevault.moodle import TokenInvalid
            raise TokenInvalid("invalidtoken", "Invalid token")

    def site_info(self):
        return {"userid": 42, "fullname": "Alice Nguyen"}


def setup(aws):
    accounts = Accounts("coursevault", aws["ddb"])
    vault = TokenVault(client=aws["sm"])
    web.app.dependency_overrides[web.get_accounts] = lambda: accounts
    web.app.dependency_overrides[web.get_vault] = lambda: vault
    web.app.dependency_overrides.pop(web.get_store, None)
    web.make_moodle = FakeMoodleInfo
    return accounts, vault


def seed(store: Store):
    store.put_course(1, "Cloud computing", "scan-1")
    store.upsert_seen({"course_id": 1, "key": "1:5:/a.pdf", "course_name": "Cloud computing", "section": "W1",
                       "module_name": "Slides", "module_type": "resource", "filename": "a.pdf", "filepath": "/",
                       "mimetype": "application/pdf", "filesize": 3, "timemodified": 1}, "scan-1", "archived")
    store.set_current(1, "1:5:/a.pdf", name_lc="a.pdf")
    store.add_version("1:5:/a.pdf", 1, "abc", s3_key="users/alice/k", s3_version="v", size=3,
                      archived_at="2026-12-07", filename="a.pdf", course_id=1, course_name="Cloud computing",
                      change="NEW")


def test_signup_link_browse_and_isolation(aws, monkeypatch):
    monkeypatch.setattr(web, "get_store", web.get_store)
    accounts, vault = setup(aws)
    import boto3
    monkeypatch.setattr(boto3, "resource", lambda *a, **k: aws["ddb"])
    c = TestClient(web.app)
    assert c.get("/healthz").json() == {"ok": True}
    assert c.get("/", follow_redirects=False).headers["location"].startswith("/login")

    # bad invite, then a good one
    r = c.post("/signup", data={"username": "alice", "password": "correct horse 1", "invite": "nope"})
    assert r.status_code == 400 and "invite" in r.text
    login(c, accounts)
    # not linked yet -> home sends you to /connect
    assert c.get("/", follow_redirects=False).headers["location"] == "/connect"
    assert "launch.php" in c.get("/connect").text
    assert c.post("/connect", data={"lms_key": "f" * 32}).status_code == 400  # LMS rejects it
    assert c.post("/connect", data={"lms_key": KEY}, follow_redirects=False).status_code == 303
    assert vault.get("alice") == KEY and accounts.get("alice")["moodle_userid"] == 42

    seed(Store("coursevault", aws["ddb"], user="alice"))
    assert "a.pdf" in c.get("/").text
    assert "Slides" in c.get("/course/1").text
    assert "abc" in c.get("/file", params={"course_id": 1, "key": "1:5:/a.pdf"}).text
    assert "a.pdf" in c.get("/search", params={"q": "a.p"}).text
    assert c.get("/download", params={"key": "users/bob/x"}, follow_redirects=False).status_code == 404

    # bob signs up in another browser and sees nothing of alice's
    bob = TestClient(web.app)
    login(bob, accounts, username="bob")
    bob.post("/connect", data={"lms_key": KEY})
    assert "a.pdf" not in bob.get("/").text
    assert bob.get("/file", params={"course_id": 1, "key": "1:5:/a.pdf"}).status_code == 404
    assert "a.pdf" not in bob.get("/search", params={"q": "a.p"}).text

    # log out, wrong password, log in again
    c.post("/logout")
    assert c.get("/", follow_redirects=False).status_code == 303
    assert c.post("/login", data={"username": "alice", "password": "wrong"}).status_code == 401
    assert c.post("/login", data={"username": "alice", "password": "correct horse 1"},
                  follow_redirects=False).status_code == 303
    # unlink deletes the key
    c.post("/disconnect")
    assert vault.get("alice") is None
    # cross-site form post is refused
    assert c.post("/scan", headers={"origin": "https://evil.example"}).status_code == 403


def test_invite_is_single_use_and_usernames_unique(aws):
    accounts = Accounts("coursevault", aws["ddb"])
    code = accounts.create_invite(uses=1)
    accounts.sign_up("alice", "correct horse 1", code)
    try:
        accounts.sign_up("bob", "correct horse 1", code)
        assert False
    except AccountError as e:
        assert "invite" in str(e)
    code2 = accounts.create_invite(uses=2)
    try:
        accounts.sign_up("alice", "another pass 1", code2)
        assert False
    except AccountError as e:
        assert "taken" in str(e)
    assert accounts.authenticate("alice", "correct horse 1")
    assert not accounts.authenticate("alice", "nope")
    assert accounts.usernames() == ["alice"]
    assert accounts.claim_scan_slot("alice", 1000) and not accounts.claim_scan_slot("alice", 1100)
    assert accounts.claim_scan_slot("alice", 1700)


def test_parse_launch_address():
    import base64
    import hashlib
    site, passport = "https://lms.hcmut.edu.vn", "abcd1234"
    sig = hashlib.md5((site + passport).encode()).hexdigest()
    url = "moodlemobile://token=" + base64.b64encode(f"{sig}:::{KEY}:::private".encode()).decode()
    assert parse_lms_key(url, site, passport) == KEY
    assert parse_lms_key(KEY) == KEY
    try:
        parse_lms_key(url, site, "other")
        assert False
    except AccountError:
        pass
