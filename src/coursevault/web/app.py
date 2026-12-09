"""Web app: Fargate service behind an Application Load Balancer, published through CloudFront (HTTPS).

Multi-user: people sign up with an invite code, log in, link their own BK-LMS account, and see only
their own archive. Browse courses, see every version of a file, what's new, search, and start a scan.
"""
import os
import secrets
import time
from pathlib import Path

import boto3
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from ..accounts import AccountError, Accounts, TokenVault, parse_lms_key
from ..config import settings
from ..log import log_event
from ..moodle import Moodle, MoodleError, TokenInvalid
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


# ---- accounts ------------------------------------------------------------
@app.get("/login")
def login_page(request: Request, next: str = "/"):
    return render(request, "login.html", {"next": next})


@app.post("/login", dependencies=[Depends(check_same_origin)])
def login(request: Request, username: str = Form(...), password: str = Form(...), next: str = Form("/"),
          accounts: Accounts = Depends(get_accounts)):
    acct = accounts.authenticate(username, password)
    if not acct:
        log_event("login_failed", username=username[:40])
        return render(request, "login.html", {"error": "Wrong username or password", "next": next}, 401)
    request.session.clear()
    request.session["user"] = acct["username"]
    log_event("login", username=acct["username"])
    return RedirectResponse(next if next.startswith("/") and not next.startswith("//") else "/", status_code=303)


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@app.get("/signup")
def signup_page(request: Request, invite: str = ""):
    return render(request, "signup.html", {"invite": invite})


@app.post("/signup", dependencies=[Depends(check_same_origin)])
def signup(request: Request, username: str = Form(...), password: str = Form(...), invite: str = Form(...),
           accounts: Accounts = Depends(get_accounts)):
    try:
        acct = accounts.sign_up(username, password, invite.strip())
    except AccountError as e:
        return render(request, "signup.html", {"error": str(e), "invite": invite, "username": username}, 400)
    request.session.clear()
    request.session["user"] = acct["username"]
    log_event("signup", username=acct["username"])
    return RedirectResponse("/connect", status_code=303)


@app.get("/connect")
def connect_page(request: Request, user: str = Depends(require_user), accounts: Accounts = Depends(get_accounts)):
    passport = secrets.token_hex(8)
    request.session["passport"] = passport
    launch = (f"{settings().moodle_url}/admin/tool/mobile/launch.php?service=moodle_mobile_app"
              f"&passport={passport}&urlscheme=moodlemobile")
    return render(request, "connect.html", {"account": accounts.get(user), "launch": launch})


@app.post("/connect", dependencies=[Depends(check_same_origin)])
def connect(request: Request, lms_key: str = Form(...), user: str = Depends(require_user),
            accounts: Accounts = Depends(get_accounts), vault: TokenVault = Depends(get_vault)):
    def fail(msg):
        return render(request, "connect.html", {"account": accounts.get(user), "error": msg, "launch": None}, 400)
    try:
        token = parse_lms_key(lms_key, settings().moodle_url, request.session.get("passport", ""))
        info = make_moodle(token).site_info()
    except AccountError as e:
        return fail(str(e))
    except TokenInvalid:
        return fail("The LMS did not accept that key. Get a fresh one and try again.")
    except (MoodleError, OSError) as e:
        log_event("lms_link_failed", username=user, error=str(e)[:200])
        return fail("Could not reach the LMS to check the key. Try again in a minute.")
    vault.put(user, token, int(info["userid"]))
    accounts.update(user, moodle_userid=int(info["userid"]), moodle_name=info.get("fullname", ""),
                    linked_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), token_invalid=None)
    request.session.pop("passport", None)
    log_event("lms_linked", username=user, moodle_userid=info["userid"])
    return RedirectResponse("/", status_code=303)


@app.post("/disconnect", dependencies=[Depends(check_same_origin)])
def disconnect(user: str = Depends(require_user), accounts: Accounts = Depends(get_accounts),
               vault: TokenVault = Depends(get_vault)):
    vault.delete(user)
    accounts.update(user, moodle_userid=None, moodle_name=None, linked_at=None)
    log_event("lms_unlinked", username=user)
    return RedirectResponse("/connect", status_code=303)


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/")
def home(request: Request, user=Depends(require_user), store: Store = Depends(get_store),
         accounts: Accounts = Depends(get_accounts)):
    account = accounts.get(user) or {}
    if not account.get("moodle_userid"):
        return RedirectResponse("/connect", status_code=303)
    return render(request, "home.html", {
        "account": account, "courses": store.courses(), "recent": store.recent_versions(30),
        "scans": store.scans(5), "watching": store.continue_watching(user)})


@app.get("/course/{course_id}")
def course(request: Request, course_id: int, user=Depends(require_user), store: Store = Depends(get_store)):
    files = sorted(store.files_in_course(course_id), key=lambda f: (f.get("section", ""), f.get("module_name", ""), f.get("filename", "")))
    sections: dict[str, list] = {}
    for f in files:
        sections.setdefault(f.get("section", ""), []).append(f)
    name = files[0]["course_name"] if files else str(course_id)
    return render(request, "course.html", {"course_id": course_id, "name": name, "sections": sections})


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
    if not (accounts.get(user) or {}).get("moodle_userid"):
        return RedirectResponse("/connect", status_code=303)
    if not accounts.claim_scan_slot(user, int(time.time())):
        log_event("scan_throttled", username=user)
        return RedirectResponse("/?scan=wait", status_code=303)
    ecs = boto3.client("ecs")
    resp = ecs.run_task(
        cluster=os.environ["ECS_CLUSTER"], taskDefinition=os.environ["CRAWLER_TASK_DEF"], count=1,
        launchType="FARGATE",
        networkConfiguration={"awsvpcConfiguration": {
            "subnets": os.environ["TASK_SUBNETS"].split(","),
            "securityGroups": os.environ["TASK_SECURITY_GROUPS"].split(","), "assignPublicIp": "ENABLED"}},
        overrides={"containerOverrides": [{"name": "crawler", "environment": [{"name": "SCAN_USER", "value": user}]}]},
        startedBy="coursevault-web")
    log_event("scan_requested", username=user, tasks=[t["taskArn"] for t in resp.get("tasks", [])],
              failures=resp.get("failures"))
    return RedirectResponse("/?scan=started", status_code=303)
