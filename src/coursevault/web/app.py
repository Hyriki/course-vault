"""Web app: Fargate service behind an Application Load Balancer, published through CloudFront (HTTPS).

Multi-user, open to anyone with a BK-LMS account: you sign in by pasting your LMS mobile-app key, the
LMS tells us whose key it is, and that LMS user is your CourseVault account. No separate passwords.
Everyone sees only their own archive. Browse courses, see every version of a file, what's new, search, and start a scan.
"""
import os
import secrets
import time
from pathlib import Path

import boto3
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from ..catalog import TYPES, by_semester, file_type, parse_course, subjects
from ..accounts import AccountError, Accounts, TokenVault, parse_lms_key
from ..config import settings
from ..log import log_event
from ..moodle import Moodle, MoodleError, TokenInvalid
from ..purge import purge_user
from ..store import Store
from .auth import check_same_origin, install, require_user

app = FastAPI(title="CourseVault")
install(app)
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def get_store(user: str = Depends(require_user)) -> Store:  # replaced in tests
    return Store(settings().table, user=user)


def get_accounts() -> Accounts:  # replaced in tests
    return Accounts(settings().table)


def get_vault() -> TokenVault:  # replaced in tests
    return TokenVault(settings().user_secret_prefix)


def make_moodle(token: str) -> Moodle:  # replaced in tests
    return Moodle(settings().moodle_url, token, settings().request_interval)


def s3():
    return boto3.client("s3")


def render(request: Request, name: str, ctx: dict | None = None, status: int = 200):
    ctx = dict(ctx or {})
    ctx.setdefault("user", request.session.get("user"))
    return templates.TemplateResponse(request, name, ctx, status_code=status)


# ---- sign in with BK-LMS -------------------------------------------------
def _launch_link(request: Request) -> str:
    passport = secrets.token_hex(8)
    request.session["passport"] = passport
    return (f"{settings().moodle_url}/admin/tool/mobile/launch.php?service=moodle_mobile_app"
            f"&passport={passport}&urlscheme=moodlemobile")


@app.get("/login")
def login_page(request: Request):
    user = request.session.get("user")
    return render(request, "login.html", {"launch": _launch_link(request),
                                          "account": get_accounts().get(user) if user else None})


@app.post("/login", dependencies=[Depends(check_same_origin)])
def login(request: Request, lms_key: str = Form(...), accounts: Accounts = Depends(get_accounts),
          vault: TokenVault = Depends(get_vault)):
    """Sign in (or sign up) by proving you hold a BK-LMS key: the LMS tells us whose it is."""
    def fail(msg, status=400):
        return render(request, "login.html", {"error": msg, "launch": _launch_link(request)}, status)
    try:
        token = parse_lms_key(lms_key, settings().moodle_url, request.session.get("passport", ""))
        info = make_moodle(token).site_info()
    except AccountError as e:
        return fail(str(e))
    except TokenInvalid:
        log_event("login_failed", reason="lms rejected key")
        return fail("BK-LMS did not accept that key. Get a fresh one with the steps below.", 401)
    except (MoodleError, OSError) as e:
        log_event("login_failed", reason="lms unreachable", error=str(e)[:200])
        return fail("Could not reach BK-LMS to check the key. Try again in a minute.", 503)
    if not info.get("userid"):
        return fail("BK-LMS did not say whose key this is.", 401)
    try:
        acct, created = accounts.sign_in(info, settings().max_users)
    except AccountError as e:
        return fail(str(e), 403)
    vault.put(acct["username"], token, int(info["userid"]))
    request.session.clear()  # new session id on sign-in
    request.session["user"] = acct["username"]
    log_event("signup" if created else "login", username=acct["username"])
    return RedirectResponse("/", status_code=303)


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@app.post("/unlink", dependencies=[Depends(check_same_origin)])
def unlink(request: Request, user: str = Depends(require_user), accounts: Accounts = Depends(get_accounts),
           vault: TokenVault = Depends(get_vault)):
    """Delete the stored LMS key and stop scanning. Signing in again re-links it."""
    vault.delete(user)
    accounts.update(user, unlinked_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    log_event("lms_unlinked", username=user)
    request.session.clear()
    return RedirectResponse("/login?unlinked=1", status_code=303)


def purge(user: str, vault: TokenVault) -> dict:  # replaced in tests
    return purge_user(user, settings().table, settings().bucket, vault)


@app.post("/delete-archive", dependencies=[Depends(check_same_origin)])
def delete_archive(request: Request, confirm: str = Form(""), user: str = Depends(require_user),
                   vault: TokenVault = Depends(get_vault)):
    """Delete this user's whole archive (all files and versions), the account and the LMS key. No undo."""
    if confirm.strip() != user:
        return RedirectResponse("/?delete=confirm", status_code=303)
    try:
        purge(user, vault)
    except Exception as e:
        log_event("purge_failed", username=user, error=str(e)[:500])
        return RedirectResponse("/?delete=error", status_code=303)
    request.session.clear()
    return RedirectResponse("/login?deleted=1", status_code=303)


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/")
def home(request: Request, user=Depends(require_user), store: Store = Depends(get_store),
         accounts: Accounts = Depends(get_accounts)):
    account = accounts.get(user) or {}
    return render(request, "home.html", {
        "account": account, "semesters": by_semester(store.courses()), "recent": store.recent_versions(30),
        "scans": store.scans(5), "watching": store.continue_watching(user)})


def _by_type(files: list[dict]) -> list[tuple[str, list[dict]]]:
    groups: dict[str, list] = {}
    for f in files:
        groups.setdefault(file_type(f.get("filename", ""), f.get("mimetype", "")), []).append(f)
    for v in groups.values():
        v.sort(key=lambda f: (f.get("section", ""), f.get("module_name", ""), f.get("filename", "")))
    return [(k, groups[k]) for k in TYPES if k in groups]


@app.get("/course/{course_id}")
def course(request: Request, course_id: int, user=Depends(require_user), store: Store = Depends(get_store)):
    meta = next((c for c in store.courses() if int(c["course_id"]) == course_id), None)
    files = store.files_in_course(course_id)
    if not meta and not files:
        raise HTTPException(404)
    name = meta["name"] if meta else files[0]["course_name"]
    return render(request, "course.html", {"course_id": course_id, "name": name, "info": parse_course(name),
                                           "types": _by_type(files)})


@app.get("/library")
def library(request: Request, open: str = "", user=Depends(require_user), store: Store = Depends(get_store)):
    """Folders: course (CODE) / [semester, when there are several] / file type / files."""
    tree = []
    for s in subjects(store.courses()):
        total = 0
        for sem in s["semesters"]:
            files = [f for cid in sem["course_ids"] for f in store.files_in_course(cid)]
            sem["types"], sem["count"] = _by_type(files), len(files)
            total += len(files)
        tree.append({**s, "count": total})
    return render(request, "library.html", {"tree": tree, "open": open})


@app.get("/file")
def file_history(request: Request, course_id: int, key: str, user=Depends(require_user), store: Store = Depends(get_store)):
    current = store.get_file(course_id, key)
    if not current:
        raise HTTPException(404)
    return render(request, "file.html", {"file": current, "versions": store.versions(key)})


@app.get("/watch")
def watch(request: Request, course_id: int, key: str, sk: str | None = None, user=Depends(require_user),
          store: Store = Depends(get_store)):
    """Player page. The video bytes come from the separate stream service (/stream/*), not from this one."""
    current = store.get_file(course_id, key)
    versions = store.versions(key)
    if not current or not versions:
        raise HTTPException(404)
    version = next((v for v in versions if v["sk"] == sk), versions[0])
    if version.get("hls_key"):
        sha = version["sha256"]
        source = {"type": "hls", "url": f"/stream/hls/{sha}/index.m3u8"}
    elif version.get("preview_key"):
        source = {"type": "mp4", "url": f"/stream/object/{version['preview_key']}"}
    elif str(current.get("mimetype", "")).startswith("video/"):
        source = {"type": "mp4", "url": f"/stream/object/{version['s3_key']}?v={version.get('s3_version', '')}"}
    else:
        raise HTTPException(400, "Not a video")
    return render(request, "watch.html", {
        "file": current, "version": version, "source": source, "course_id": course_id})


@app.get("/download")
def download(key: str, version: str | None = None, user=Depends(require_user)):
    if not key.startswith(f"users/{user}/") or ".." in key:
        raise HTTPException(404)
    params = {"Bucket": settings().bucket, "Key": key}
    if version and version != "null":
        params["VersionId"] = version
    url = s3().generate_presigned_url("get_object", Params=params, ExpiresIn=300)
    return RedirectResponse(url, status_code=302)


@app.get("/search")
def search(request: Request, q: str = "", user=Depends(require_user), store: Store = Depends(get_store)):
    results = store.search(q.strip()) if len(q.strip()) >= 2 else []
    return render(request, "search.html", {"q": q, "results": results})


@app.post("/scan", dependencies=[Depends(check_same_origin)])
def scan_now(user=Depends(require_user), accounts: Accounts = Depends(get_accounts)):
    """Start the crawler for this user as a one-off Fargate task (same task definition the scheduler uses)."""
    if not accounts.claim_scan_slot(user, int(time.time())):
        log_event("scan_throttled", username=user)
        return RedirectResponse("/?scan=wait", status_code=303)
    ecs = boto3.client("ecs")
    try:
        resp = ecs.run_task(
            cluster=os.environ["ECS_CLUSTER"], taskDefinition=os.environ["CRAWLER_TASK_DEF"], count=1,
            launchType="FARGATE",
            networkConfiguration={"awsvpcConfiguration": {
                "subnets": os.environ["TASK_SUBNETS"].split(","),
                "securityGroups": os.environ["TASK_SECURITY_GROUPS"].split(","), "assignPublicIp": "ENABLED"}},
            overrides={"containerOverrides": [{"name": "crawler", "environment": [{"name": "SCAN_USER", "value": user}]}]},
            startedBy="coursevault-web")
    except Exception as e:
        log_event("scan_request_failed", username=user, error=str(e)[:500])
        accounts.update(user, last_scan_request=None)  # failed start should not use up the cooldown
        return RedirectResponse("/?scan=error", status_code=303)
    if resp.get("failures"):
        log_event("scan_request_failed", username=user, failures=resp["failures"])
        accounts.update(user, last_scan_request=None)
        return RedirectResponse("/?scan=error", status_code=303)
    log_event("scan_requested", username=user, tasks=[t["taskArn"] for t in resp.get("tasks", [])],
              failures=resp.get("failures"))
    return RedirectResponse("/?scan=started", status_code=303)
