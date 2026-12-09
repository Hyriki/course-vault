"""Web app: Fargate service behind an Application Load Balancer.

Browse courses, see every version of a file, what's new, search, and start a scan.
Personal archive: protected with HTTP Basic auth (password from Secrets Manager via ECS secrets),
and the ALB security group only allows the team's IP addresses.
"""
import os
import secrets
from pathlib import Path

import boto3
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.templating import Jinja2Templates

from ..config import settings
from ..log import log_event
from ..store import Store

app = FastAPI(title="CourseVault")
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
security = HTTPBasic()


def get_store() -> Store:  # replaced in tests
    return Store(settings().table)


def s3():
    return boto3.client("s3")


def require_user(creds: HTTPBasicCredentials = Depends(security)):
    password = os.environ.get("APP_PASSWORD")
    if not password:
        raise HTTPException(503, "APP_PASSWORD is not configured")
    ok_user = secrets.compare_digest(creds.username, os.environ.get("APP_USER", "me"))
    ok_pass = secrets.compare_digest(creds.password, password)
    if not (ok_user and ok_pass):
        raise HTTPException(401, "Wrong user or password", headers={"WWW-Authenticate": "Basic"})
    return creds.username


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/")
def home(request: Request, user=Depends(require_user), store: Store = Depends(get_store)):
    return templates.TemplateResponse(request, "home.html", {
        "courses": store.courses(), "recent": store.recent_versions(30), "scans": store.scans(5),
        "watching": store.continue_watching(user)})


@app.get("/course/{course_id}")
def course(request: Request, course_id: int, user=Depends(require_user), store: Store = Depends(get_store)):
    files = sorted(store.files_in_course(course_id), key=lambda f: (f.get("section", ""), f.get("module_name", ""), f.get("filename", "")))
    sections: dict[str, list] = {}
    for f in files:
        sections.setdefault(f.get("section", ""), []).append(f)
    name = files[0]["course_name"] if files else str(course_id)
    return templates.TemplateResponse(request, "course.html", {"course_id": course_id, "name": name, "sections": sections})


@app.get("/file")
def file_history(request: Request, course_id: int, key: str, user=Depends(require_user), store: Store = Depends(get_store)):
    current = store.get_file(course_id, key)
    if not current:
        raise HTTPException(404)
    return templates.TemplateResponse(request, "file.html", {"file": current, "versions": store.versions(key)})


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
        sha = version["hls_key"].split("/")[1]
        source = {"type": "hls", "url": f"/stream/hls/{sha}/index.m3u8"}
    elif version.get("preview_key"):
        source = {"type": "mp4", "url": f"/stream/object/{version['preview_key']}"}
    elif str(current.get("mimetype", "")).startswith("video/"):
        source = {"type": "mp4", "url": f"/stream/object/{version['s3_key']}?v={version.get('s3_version', '')}"}
    else:
        raise HTTPException(400, "Not a video")
    return templates.TemplateResponse(request, "watch.html", {
        "file": current, "version": version, "source": source, "course_id": course_id})


@app.get("/download")
def download(key: str, version: str | None = None, user=Depends(require_user)):
    params = {"Bucket": settings().bucket, "Key": key}
    if version and version != "null":
        params["VersionId"] = version
    url = s3().generate_presigned_url("get_object", Params=params, ExpiresIn=300)
    return RedirectResponse(url, status_code=302)


@app.get("/search")
def search(request: Request, q: str = "", user=Depends(require_user), store: Store = Depends(get_store)):
    results = store.search(q.strip()) if len(q.strip()) >= 2 else []
    return templates.TemplateResponse(request, "search.html", {"q": q, "results": results})


@app.post("/scan")
def scan_now(user=Depends(require_user)):
    """Start the crawler as a one-off Fargate task (same task definition the scheduler uses)."""
    ecs = boto3.client("ecs")
    resp = ecs.run_task(
        cluster=os.environ["ECS_CLUSTER"], taskDefinition=os.environ["CRAWLER_TASK_DEF"], count=1,
        launchType="FARGATE",
        networkConfiguration={"awsvpcConfiguration": {
            "subnets": os.environ["TASK_SUBNETS"].split(","),
            "securityGroups": os.environ["TASK_SECURITY_GROUPS"].split(","), "assignPublicIp": "ENABLED"}},
        startedBy="coursevault-web")
    log_event("scan_requested", tasks=[t["taskArn"] for t in resp.get("tasks", [])], failures=resp.get("failures"))
    return RedirectResponse("/", status_code=303)
