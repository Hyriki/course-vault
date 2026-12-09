"""Streaming service: a separate Fargate service behind the same ALB (path /stream/*).

Serves archived lecture videos to the browser player:
- HLS playlists and segments made by the media processor (adaptive, seekable, cache-friendly)
- byte-range requests (HTTP 206) on the 480p MP4 preview or the original file, for plain <video> playback
- watch progress, so the web app can offer "continue watching"

Why a Fargate service and not Lambda: one lecture is hundreds of MB to several GB and a viewer keeps
the connection open for the whole lecture. Lambda behind an ALB can return at most 1 MB per response;
buffered function URLs 6 MB; response streaming 200 MB, throttled to 2 MB/s after the first 6 MB, and
every invocation stops at 15 minutes. A container streams any size for as long as the viewer watches,
from S3 in small chunks with constant memory, and scales on the ALB's request count.
"""
import os
import re

import boto3
from botocore.exceptions import ClientError
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel

from .config import settings
from .log import log_event
from .store import Store
from .web.auth import install, require_user

CHUNK = 256 * 1024
TYPES = {".m3u8": "application/vnd.apple.mpegurl", ".ts": "video/mp2t", ".mp4": "video/mp4",
         ".webm": "video/webm", ".mkv": "video/x-matroska", ".mov": "video/quicktime", ".jpg": "image/jpeg"}
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")

app = FastAPI(title="CourseVault stream")
install(app)  # same signed session cookie as the web app
_s3 = None


def s3():
    global _s3
    if _s3 is None:
        _s3 = boto3.client("s3")
    return _s3


def get_store(user: str = Depends(require_user)) -> Store:
    return Store(settings().table, user=user)


def bucket() -> str:
    return settings().bucket


@app.get("/stream/healthz")
def healthz():
    return {"ok": True}


@app.get("/stream/object/{key:path}")
def stream_object(key: str, request: Request, v: str | None = None, user=Depends(require_user)):
    """Stream one S3 object, honouring a single HTTP Range (what <video> and hls.js send)."""
    # Only the logged-in user's own originals and derived files.
    mine = (f"users/{user}/courses/", f"users/{user}/derived/")
    if not key.startswith(mine) or ".." in key:
        raise HTTPException(404)
    params = {"Bucket": bucket(), "Key": key}
    if v and v != "null":
        params["VersionId"] = v
    rng = request.headers.get("range")
    if rng:
        if not RANGE_RE.match(rng.strip()) or rng.strip() == "bytes=-":
            raise HTTPException(416, "Only single byte ranges are supported")
        params["Range"] = rng.strip()
    try:
        obj = s3().get_object(**params)
    except ClientError as e:
        code = e.response["Error"]["Code"]
        if code in ("NoSuchKey", "NoSuchVersion", "404"):
            raise HTTPException(404)
        if code == "InvalidRange":
            size = _size(params)
            raise HTTPException(416, headers={"Content-Range": f"bytes */{size}"})
        raise
    ext = os.path.splitext(key)[1].lower()
    headers = {"Accept-Ranges": "bytes", "Content-Length": str(obj["ContentLength"]),
               "Cache-Control": "private, max-age=3600"}
    status = 200
    if obj.get("ContentRange"):
        headers["Content-Range"] = obj["ContentRange"]
        status = 206
    log_event("stream_served", key=key, status=status, bytes=obj["ContentLength"], range=rng)
    body = obj["Body"]
    return StreamingResponse(_chunks(body), status_code=status, headers=headers,
                             media_type=TYPES.get(ext, obj.get("ContentType") or "application/octet-stream"))


@app.get("/stream/hls/{sha}/{name}")
def hls(sha: str, name: str, user=Depends(require_user)):
    """HLS playlist and segments. Paths in the playlist are relative, so they resolve back to this route."""
    if not re.fullmatch(r"[0-9a-f]{64}", sha) or not re.fullmatch(r"(index\.m3u8|seg_\d{5}\.ts)", name):
        raise HTTPException(404)
    key = f"users/{user}/derived/{sha}/hls/{name}"
    try:
        obj = s3().get_object(Bucket=bucket(), Key=key)
    except ClientError:
        raise HTTPException(404)
    media = TYPES[os.path.splitext(name)[1]]
    cache = "private, max-age=60" if name.endswith(".m3u8") else "private, max-age=86400, immutable"
    return StreamingResponse(_chunks(obj["Body"]), media_type=media,
                             headers={"Content-Length": str(obj["ContentLength"]), "Cache-Control": cache})


class Progress(BaseModel):
    file_key: str
    position: float
    duration: float | None = None
    filename: str | None = None
    course_id: int | None = None


@app.post("/stream/progress")
def save_progress(p: Progress, user=Depends(require_user), store: Store = Depends(get_store)):
    store.save_progress(user, p.file_key, round(p.position, 1), p.duration and round(p.duration, 1),
                        filename=p.filename, course_id=p.course_id)
    return Response(status_code=204)


@app.get("/stream/progress")
def get_progress(file_key: str, user=Depends(require_user), store: Store = Depends(get_store)):
    item = store.get_progress(user, file_key)
    return {"position": float(item["position"]) if item else 0.0}


def _chunks(body):
    try:
        for chunk in body.iter_chunks(CHUNK):
            yield chunk
    finally:
        body.close()


def _size(params: dict) -> int:
    head = {k: v for k, v in params.items() if k != "Range"}
    return s3().head_object(**head)["ContentLength"]
