import os

from fastapi.testclient import TestClient

from coursevault.store import Store
from coursevault.web import app as web


def test_pages(aws):
    os.environ["APP_PASSWORD"] = "pw"
    store = Store("coursevault", aws["ddb"])
    store.put_course(1, "Cloud computing", "scan-1")
    store.upsert_seen({"course_id": 1, "key": "1:5:/a.pdf", "course_name": "Cloud computing", "section": "W1",
                       "module_name": "Slides", "module_type": "resource", "filename": "a.pdf", "filepath": "/",
                       "mimetype": "application/pdf", "filesize": 3, "timemodified": 1}, "scan-1", "archived")
    store.set_current(1, "1:5:/a.pdf", name_lc="a.pdf")
    store.add_version("1:5:/a.pdf", 1, "abc", s3_key="k", s3_version="v", size=3, archived_at="2026-12-07",
                      filename="a.pdf", course_id=1, course_name="Cloud computing", change="NEW")
    web.app.dependency_overrides[web.get_store] = lambda: store
    c = TestClient(web.app)
    assert c.get("/healthz").json() == {"ok": True}
    assert c.get("/").status_code == 401
    auth = ("me", "pw")
    assert "a.pdf" in c.get("/", auth=auth).text
    assert "Slides" in c.get("/course/1", auth=auth).text
    assert "abc" in c.get("/file", params={"course_id": 1, "key": "1:5:/a.pdf"}, auth=auth).text
    assert "a.pdf" in c.get("/search", params={"q": "a.p"}, auth=auth).text
