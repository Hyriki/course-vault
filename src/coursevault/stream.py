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
import zipfile
from urllib.parse import quote

import boto3
from botocore.exceptions import ClientError
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel

from .catalog import file_type, parse_course, subjects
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


# ---- "Download All": one folder of the archive as a zip, streamed ----------------------------------
# Built on the fly from S3 while the browser downloads it: nothing is staged on disk or in memory
# beyond one chunk, so a folder of lecture videos (many GB) streams for as long as it takes. This is
# exactly what a Lambda response (6 MB buffered / 200 MB streamed, 15 min max) cannot do.

class _Pipe:
    """Unseekable file object for ZipFile: collects what it writes so the generator can yield it."""

    def __init__(self):
        self.buf = bytearray()
        self.pos = 0

    def write(self, b):
        self.buf += b
        self.pos += len(b)
        return len(b)

    def tell(self):
        return self.pos

    def flush(self):
        pass

    def take(self) -> bytes:
        out, self.buf = bytes(self.buf), bytearray()
        return out


def _clean(part: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", str(part)).strip() or "_"


def folder_files(store: Store, code: str = "", semester: str = "", kind: str = "", course_id: int | None = None):
    """(zip name, [(path in zip, s3 key, s3 version)]) for an archive folder, same layout as /library."""
    subs = subjects(store.courses())
    if course_id is not None:
        name = next((c["name"] for c in store.courses() if int(c["course_id"]) == course_id), str(course_id))
        info = parse_course(name)
        picked = [(info.folder, [(None, [course_id])])]
        zip_name = f"{info.folder} {info.semester}"
    else:
        sub = next((x for x in subs if x["code"] == code), None)
        if not sub:
            raise HTTPException(404)
        sems = [x for x in sub["semesters"] if not semester or x["semester"] == semester]
        if not sems:
            raise HTTPException(404)
        picked = [(sub["folder"], [(x["semester"] if sub["multi"] else None, x["course_ids"]) for x in sems])]
        zip_name = " ".join(p for p in (sub["folder"], semester, kind) if p)
    entries, seen = [], set()
    for folder, sems in picked:
        for sem, course_ids in sems:
            for cid in course_ids:
                for f in store.files_in_course(cid):
                    if not f.get("current_s3_key"):
                        continue
                    t = file_type(f.get("filename", ""), f.get("mimetype", ""))
                    if kind and t != kind:
                        continue
                    parts = [folder] + ([sem] if sem else []) + ([] if kind else [t]) + [f.get("section") or "_", f["filename"]]
                    path = "/".join(_clean(x) for x in parts)
                    if path in seen:  # same file name twice in a section: keep both
                        root, ext = os.path.splitext(path)
                        path = f"{root} ({len(seen)}){ext}"
                    seen.add(path)
                    entries.append((path, f["current_s3_key"], f.get("current_s3_version")))
    return zip_name, sorted(entries)


@app.get("/stream/zip")
def download_folder(code: str = "", semester: str = "", kind: str = "", course_id: int | None = None,
                    user=Depends(require_user), store: Store = Depends(get_store)):
    zip_name, entries = folder_files(store, code, semester, kind, course_id)
    if not entries:
        raise HTTPException(404, "No archived files in this folder yet")
    prefix = f"users/{user}/"

    def generate():
        pipe = _Pipe()
        sent = 0
        with zipfile.ZipFile(pipe, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
            for path, key, version in entries:
                if not key.startswith(prefix):
                    continue  # never anything outside this user's archive
                params = {"Bucket": bucket(), "Key": key}
                if version and version != "null":
                    params["VersionId"] = version
                try:
                    body = s3().get_object(**params)["Body"]
                except ClientError:
                    log_event("zip_entry_missing", key=key)
                    continue
                with zf.open(path, "w", force_zip64=True) as out:
                    for chunk in body.iter_chunks(CHUNK):
                        out.write(chunk)
                        data = pipe.take()
                        sent += len(data)
                        yield data
                body.close()
                yield pipe.take()
        tail = pipe.take()
        sent += len(tail)
        yield tail
        log_event("zip_served", files=len(entries), bytes=sent, folder=zip_name)

    filename = _clean(zip_name) + ".zip"
    return StreamingResponse(generate(), media_type="application/zip", headers={
        "Content-Disposition": f"attachment; filename=\"archive.zip\"; filename*=UTF-8''{quote(filename)}",
        "Cache-Control": "private, no-store"})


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
