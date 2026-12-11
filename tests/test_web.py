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


def test_semesters_and_library_folders(aws, monkeypatch):
    setup(aws, monkeypatch)
    c = login(TestClient(web.app), ALICE_KEY)
    store = Store("coursevault", aws["ddb"], user="m42")
    courses = {1: "Cloud computing (CO3141)_THOẠI NAM (CLC_HK261) [CC01]", 2: "Cloud computing (CO3141)_Video",
               3: "Operating Systems (CO2017)_LÊ THANH VÂN (CLC_HK242) [CC03]"}
    files = [(1, "lec1.pdf", "application/pdf"), (2, "week1.mp4", "video/mp4"), (3, "os.pptx", ""), (3, "lab.zip", "")]
    for cid, name in courses.items():
        store.put_course(cid, name, "s1")
    for i, (cid, fn, mt) in enumerate(files):
        store.upsert_seen({"course_id": cid, "key": f"{cid}:{i}:/{fn}", "course_name": courses[cid], "section": "W1",
                           "module_name": "M", "module_type": "resource", "filename": fn, "filepath": "/",
                           "mimetype": mt, "filesize": 3, "timemodified": 1}, "s1", "archived")
    home = c.get("/").text
    assert home.index("HK261 · Học kỳ 1 2026-2027") < home.index("HK242") < home.index("Video bài giảng")
    lib = c.get("/library").text
    assert "Cloud computing (CO3141)" in lib and "Operating Systems (CO2017)" in lib
    cloud = lib[lib.index("Cloud computing (CO3141)"):lib.index("Operating Systems (CO2017)")]
    assert "HK261" in cloud and "Video bài giảng" in cloud      # two "semesters" -> semester folders
    assert "📁 Tài liệu" in cloud and "📁 Video" in cloud
    os_part = lib[lib.index("Operating Systems (CO2017)"):]
    assert "HK242 ·" not in os_part                             # one semester -> no semester folder
    assert "📁 Slide" in os_part and "📁 Code &amp; nén" in os_part
    page = c.get("/course/3").text
    assert "📁 Slide" in page and "os.pptx" in page


def test_delete_my_archive_removes_only_that_user(aws, monkeypatch):
    from coursevault.purge import purge_user
    accounts, vault = setup(aws, monkeypatch)
    monkeypatch.setattr(web, "purge", lambda user, v: purge_user(user, "coursevault", "archive", v,
                                                                  aws["ddb"], aws["s3"]))
    alice, bob = TestClient(web.app), TestClient(web.app)
    login(alice, ALICE_KEY)
    login(bob, BOB_KEY)
    for user in ("m42", "m77"):
        seed(Store("coursevault", aws["ddb"], user=user))
        for body in (b"v1", b"v2"):  # two versions of the same key
            aws["s3"].put_object(Bucket="archive", Key=f"users/{user}/courses/C/a.pdf", Body=body)
    aws["s3"].delete_object(Bucket="archive", Key="users/m42/courses/C/a.pdf")  # plus a delete marker
    assert int(aws["ddb"].Table("coursevault").get_item(Key={"pk": "ACCOUNTS", "sk": "#COUNT"})["Item"]["n"]) == 2

    # wrong confirmation does nothing
    r = alice.post("/delete-archive", data={"confirm": "m77"}, follow_redirects=False)
    assert r.headers["location"] == "/?delete=confirm" and accounts.get("m42")

    r = alice.post("/delete-archive", data={"confirm": "m42"}, follow_redirects=False)
    assert r.headers["location"] == "/login?deleted=1"
    assert accounts.get("m42") is None and vault.get("m42") is None
    assert accounts.usernames() == ["m77"]
    assert int(aws["ddb"].Table("coursevault").get_item(Key={"pk": "ACCOUNTS", "sk": "#COUNT"})["Item"]["n"]) == 1
    left = [i["pk"] for i in aws["ddb"].Table("coursevault").scan()["Items"]]
    assert not any(pk.startswith("U#m42#") for pk in left) and any(pk.startswith("U#m77#") for pk in left)
    versions = aws["s3"].list_object_versions(Bucket="archive", Prefix="users/")
    keys = [v["Key"] for v in versions.get("Versions", []) + versions.get("DeleteMarkers", [])]
    assert keys == ["users/m77/courses/C/a.pdf"] * 2
    assert alice.get("/", follow_redirects=False).headers["location"] == "/login"  # signed out

    # bob is untouched; running the purge again is harmless
    assert "a.pdf" in bob.get("/").text and vault.get("m77") == BOB_KEY
    assert purge_user("m42", "coursevault", "archive", vault, aws["ddb"], aws["s3"])["objects"] == 0
