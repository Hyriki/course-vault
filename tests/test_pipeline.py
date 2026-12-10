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
    key = s3_key({"user": "alice", "course_id": 1, "course_name": "Cloud computing (CO3141)_THOẠI NAM (CLC_HK261) [CC01]",
                  "section": "Week 1", "cmid": 5, "module_name": "Slides", "filepath": "/a/b/", "filename": "lec 1.pdf",
                  "mimetype": "application/pdf"})
    assert key == "users/alice/courses/Cloud computing (CO3141)/HK261/Tài liệu/Week 1/5-Slides/a/b/lec 1.pdf"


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


def test_crawler_kicks_downloaders(aws, contents):
    from coursevault.crawler import DownloaderKick

    class Ecs:
        desired, updates = 0, []

        def describe_services(self, **kw):
            return {"services": [{"desiredCount": Ecs.desired}]}

        def update_service(self, **kw):
            Ecs.desired = kw["desiredCount"]
            Ecs.updates.append(kw["desiredCount"])

    kick = DownloaderKick(Ecs(), "c", "downloader", max_tasks=5, per_task=15)
    store = Store("coursevault", aws["ddb"], user="alice")
    crawler.run(FakeMoodle(contents, {}), store, aws["sqs"], aws["download"], max_bytes=10_000, kick=kick)
    assert Ecs.updates == [1]          # 2 files queued -> 1 task, started without waiting for the alarm
    kick(40)
    assert Ecs.updates == [1, 3]       # more work -> more tasks
    kick(10_000)
    assert Ecs.updates[-1] == 5        # never above the max
    kick(1)
    assert Ecs.updates[-1] == 5        # never lowers it


def test_concurrent_loop_handles_all_messages(aws):
    import threading
    from coursevault.worker_loop import Loop
    for i in range(12):
        aws["sqs"].send_message(QueueUrl=aws["download"], MessageBody=json.dumps({"key": str(i)}))
    seen, lock = [], threading.Lock()
    loop = Loop(aws["download"], None, "test", visibility=60, concurrency=4)
    loop.sqs = aws["sqs"]

    def handler(body, receives):
        with lock:
            seen.append(body["key"])
            if len(seen) == 12:
                loop.stopping.set()
    loop.handler = handler
    threading.Timer(60, loop.stopping.set).start()  # safety net
    loop.run()
    assert sorted(seen, key=int) == [str(i) for i in range(12)]
    assert loop._busy == 0
