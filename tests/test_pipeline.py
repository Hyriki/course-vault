import json

from coursevault import crawler
from coursevault.downloader import Downloader, s3_key
from coursevault.store import Store
from coursevault.worker_loop import PermanentError

from conftest import FakeMoodle


def receive_all(aws, queue):
    out = []
    while True:
        msgs = aws["sqs"].receive_message(QueueUrl=aws[queue], MaxNumberOfMessages=10).get("Messages", [])
        if not msgs:
            return out
        for m in msgs:
            out.append(json.loads(m["Body"]))
            aws["sqs"].delete_message(QueueUrl=aws[queue], ReceiptHandle=m["ReceiptHandle"])


def run_scan(aws, moodle, store):
    return crawler.run(moodle, store, aws["sqs"], aws["download"], max_bytes=10_000)


def test_full_cycle_new_changed_removed_duplicate(aws, contents):
    store = Store("coursevault", aws["ddb"], user="alice")
    moodle = FakeMoodle(contents, {"Intro.pdf": b"pdf-version-1", "lab1.zip": b"zipdata"})

    # 1) first scan = backfill: 2 files queued, the huge video skipped, no notifications
    totals = run_scan(aws, moodle, store)
    assert (totals["new"], totals["skipped"]) == (2, 1)
    jobs = receive_all(aws, "download")
    assert len(jobs) == 2 and not any(j["notify"] for j in jobs)

    dl = Downloader(lambda u: moodle, lambda u: store, aws["s3"], "archive", aws["sqs"], aws["process"], max_bytes=10_000)
    for job in jobs:
        dl(job)
    intro = next(j for j in jobs if j["filename"] == "Intro.pdf")
    assert store.get_file(142849, intro["key"])["status"] == "archived"
    assert len(receive_all(aws, "process")) == 1  # the PDF goes on to text extraction

    # 2) duplicate SQS delivery: no second version
    dl(intro)
    assert len(store.versions(intro["key"])) == 1

    # 3) second scan, nothing changed
    assert run_scan(aws, moodle, store)["unchanged"] == 2
    assert receive_all(aws, "download") == []

    # 4) lecturer replaces Intro.pdf and deletes the lab folder
    contents[0]["modules"][0]["contents"][0].update(timemodified=1760000000, filesize=13)
    contents[1]["modules"] = [m for m in contents[1]["modules"] if m["id"] != 601]
    moodle.files["Intro.pdf"] = b"pdf-version-2"
    totals = run_scan(aws, moodle, store)
    assert (totals["changed"], totals["removed"]) == (1, 1)
    job = receive_all(aws, "download")[0]
    assert job["change"] == "CHANGED" and job["notify"] is True
    dl(job)
    versions = store.versions(intro["key"])
    assert len(versions) == 2
    assert len({v["s3_version"] for v in versions}) == 2  # S3 versioning kept both copies
    lab_key = "142849:601:/labs/lab1.zip"
    assert store.get_file(142849, lab_key)["status"] == "removed"
    assert len(store.versions(lab_key)) == 1  # archived copy is kept


def test_missing_file_is_permanent(aws, contents):
    store = Store("coursevault", aws["ddb"], user="alice")
    moodle = FakeMoodle(contents, {})
    run_scan(aws, moodle, store)
    job = receive_all(aws, "download")[0]
    dl = Downloader(lambda u: moodle, lambda u: store, aws["s3"], "archive")
    try:
        dl(job)
        assert False, "expected PermanentError"
    except PermanentError:
        pass


def test_s3_key_is_readable():
    key = s3_key({"user": "alice", "course_id": 1, "course_name": "Cloud: CO3141", "section": "Week 1", "cmid": 5,
                  "module_name": "Slides", "filepath": "/a/b/", "filename": "lec 1.pdf"})
    assert key == "users/alice/courses/1-Cloud_ CO3141/Week 1/5-Slides/a/b/lec 1.pdf"


def test_users_do_not_see_each_other(aws, contents):
    alice = Store("coursevault", aws["ddb"], user="alice")
    bob = Store("coursevault", aws["ddb"], user="bob")
    moodle = FakeMoodle(contents, {"Intro.pdf": b"pdf", "lab1.zip": b"zip"})
    run_scan(aws, moodle, alice)
    jobs = receive_all(aws, "download")
    assert {j["user"] for j in jobs} == {"alice"}
    dl = Downloader(lambda u: moodle, lambda u: Store("coursevault", aws["ddb"], user=u), aws["s3"], "archive")
    for job in jobs:
        dl(job)
    assert len(alice.courses()) == 1 and alice.recent_versions()
    assert bob.courses() == [] and bob.recent_versions() == [] and bob.files_in_course(142849) == []
    assert bob.search("intro") == [] and alice.search("intro")
    keys = [o["Key"] for o in aws["s3"].list_objects_v2(Bucket="archive")["Contents"]]
    assert keys and all(k.startswith("users/alice/") for k in keys)
