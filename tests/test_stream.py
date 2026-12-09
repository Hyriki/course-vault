from fastapi.testclient import TestClient

from coursevault import stream
from coursevault.accounts import Accounts
from coursevault.store import Store
from coursevault.web import app as web

from conftest import login

SHA = "a" * 64
U = "users/alice"


def session_cookie(aws, username="alice"):
    """Log in on the web app; the stream service accepts the same signed cookie."""
    accounts = Accounts("coursevault", aws["ddb"])
    web.app.dependency_overrides[web.get_accounts] = lambda: accounts
    c = login(TestClient(web.app), accounts, username=username)
    return c.cookies.get("cv_session")


def client(aws, monkeypatch, username="alice"):
    monkeypatch.setattr(stream, "_s3", aws["s3"])
    monkeypatch.setattr(stream, "bucket", lambda: "archive")
    store = Store("coursevault", aws["ddb"], user=username)
    stream.app.dependency_overrides[stream.get_store] = lambda: store
    c = TestClient(stream.app)
    c.cookies.set("cv_session", session_cookie(aws, username))
    return c, store


def test_range_requests(aws, monkeypatch):
    c, _ = client(aws, monkeypatch)
    data = bytes(range(256)) * 4096  # 1 MiB
    aws["s3"].put_object(Bucket="archive", Key=f"{U}/derived/{SHA}/preview.mp4", Body=data)
    url = f"/stream/object/{U}/derived/{SHA}/preview.mp4"

    assert TestClient(stream.app).get(url).status_code == 401  # no session
    full = c.get(url)
    assert full.status_code == 200 and full.content == data and full.headers["accept-ranges"] == "bytes"

    part = c.get(url, headers={"Range": "bytes=100-199"})
    assert part.status_code == 206 and part.content == data[100:200]
    assert part.headers["content-range"] == f"bytes 100-199/{len(data)}"

    tail = c.get(url, headers={"Range": "bytes=-10"})
    assert tail.status_code == 206 and tail.content == data[-10:]

    assert c.get(url, headers={"Range": "bytes=0-1,5-6"}).status_code == 416
    assert c.get("/stream/object/secret/x").status_code == 404
    aws["s3"].put_object(Bucket="archive", Key=f"users/bob/derived/{SHA}/preview.mp4", Body=b"bob's")
    assert c.get(f"/stream/object/users/bob/derived/{SHA}/preview.mp4").status_code == 404  # not yours
    assert c.get(f"/stream/object/{U}/derived/{SHA}/missing.mp4").status_code == 404


def test_old_version_streams(aws, monkeypatch):
    c, _ = client(aws, monkeypatch)
    v1 = aws["s3"].put_object(Bucket="archive", Key=f"{U}/courses/1/lec.mp4", Body=b"first")["VersionId"]
    aws["s3"].put_object(Bucket="archive", Key=f"{U}/courses/1/lec.mp4", Body=b"second")
    assert c.get(f"/stream/object/{U}/courses/1/lec.mp4", params={"v": v1}).content == b"first"
    assert c.get(f"/stream/object/{U}/courses/1/lec.mp4").content == b"second"


def test_hls_routes(aws, monkeypatch):
    c, _ = client(aws, monkeypatch)
    aws["s3"].put_object(Bucket="archive", Key=f"{U}/derived/{SHA}/hls/index.m3u8", Body=b"#EXTM3U\nseg_00000.ts\n")
    aws["s3"].put_object(Bucket="archive", Key=f"{U}/derived/{SHA}/hls/seg_00000.ts", Body=b"TS")
    pl = c.get(f"/stream/hls/{SHA}/index.m3u8")
    assert pl.status_code == 200 and pl.headers["content-type"].startswith("application/vnd.apple.mpegurl")
    seg = c.get(f"/stream/hls/{SHA}/seg_00000.ts")
    assert seg.content == b"TS" and "immutable" in seg.headers["cache-control"]
    assert c.get(f"/stream/hls/{SHA}/../../x").status_code == 404
    assert c.get("/stream/hls/notasha/index.m3u8").status_code == 404


def test_progress_and_continue_watching(aws, monkeypatch):
    c, store = client(aws, monkeypatch)
    key = "1:9:/lecture.mp4"
    assert c.get("/stream/progress", params={"file_key": key}).json() == {"position": 0.0}
    r = c.post("/stream/progress", json={"file_key": key, "position": 600.4, "duration": 5400,
                                                    "filename": "lecture.mp4", "course_id": 1})
    assert r.status_code == 204
    assert c.get("/stream/progress", params={"file_key": key}).json() == {"position": 600.4}
    assert [w["sk"] for w in store.continue_watching("alice")] == [key]
    store.save_progress("alice", key, 5390, 5400)  # finished: drops off the list
    assert store.continue_watching("alice") == []


def test_watch_page_uses_hls(aws, monkeypatch):
    accounts = Accounts("coursevault", aws["ddb"])
    web.app.dependency_overrides[web.get_accounts] = lambda: accounts
    c = login(TestClient(web.app), accounts)
    store = Store("coursevault", aws["ddb"], user="alice")
    key = "1:9:/lecture.mp4"
    store.upsert_seen({"course_id": 1, "key": key, "course_name": "Cloud", "section": "W1", "module_name": "Rec",
                       "module_type": "resource", "filename": "lecture.mp4", "filepath": "/",
                       "mimetype": "video/mp4", "filesize": 3, "timemodified": 1}, "s1", "archived")
    store.add_version(key, 1, SHA, s3_key=f"{U}/courses/1/lecture.mp4", s3_version="v1", size=3,
                      archived_at="2026-12-09", filename="lecture.mp4", course_id=1, course_name="Cloud")
    store.update_version(key, f"VER#{1:012d}#{SHA}", hls_key=f"{U}/derived/{SHA}/hls/index.m3u8",
                         duration_seconds=5400)
    web.app.dependency_overrides[web.get_store] = lambda: store
    try:
        page = c.get("/watch", params={"course_id": 1, "key": key})
    finally:
        web.app.dependency_overrides.pop(web.get_store, None)
    assert page.status_code == 200
    assert f"/stream/hls/{SHA}/index.m3u8" in page.text and "90 min" in page.text
