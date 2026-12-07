"""Media processor: Fargate service (0-N tasks, large ephemeral storage) for heavy follow-up work.

- video/*  -> 480p H.264 preview copy + thumbnail (ffmpeg). Lecture videos can be GBs and take
              longer than Lambda's 15-minute limit: this is the job that needs Fargate.
- PDF      -> text (pdftotext) for full-text search in the web app.
Outputs go to derived/<sha256>/..., referenced from the version item in DynamoDB.
"""
import os
import subprocess
import sys
import tempfile
import time

import boto3

from .config import settings
from .log import log_event
from .store import Store
from .worker_loop import Loop, PermanentError

SEARCH_TEXT_LIMIT = 30_000  # characters kept in DynamoDB (items are max 400 KB)


class MediaProcessor:
    def __init__(self, store: Store, s3, bucket: str, work_dir: str = "/tmp"):
        self.store, self.s3, self.bucket, self.work_dir = store, s3, bucket, work_dir

    def __call__(self, msg: dict, receives: int = 1):
        os.makedirs(self.work_dir, exist_ok=True)
        started = time.monotonic()
        with tempfile.TemporaryDirectory(dir=self.work_dir) as tmp:
            src = os.path.join(tmp, "source")
            self.s3.download_file(self.bucket, msg["s3_key"], src, ExtraArgs={"VersionId": msg["s3_version"]}
                                  if msg.get("s3_version") not in (None, "null") else None)
            prefix = f"derived/{msg['sha256']}"
            if msg["mimetype"].startswith("video/"):
                fields = self._video(src, tmp, prefix)
            elif msg["mimetype"] == "application/pdf":
                fields = self._pdf(src, msg)
            else:
                raise PermanentError(f"nothing to do for {msg['mimetype']}")
        fields["processed_seconds"] = round(time.monotonic() - started, 1)
        self.store.update_version(msg["key"], msg["version_sk"], **fields)
        log_event("media_processed", key=msg["key"], mimetype=msg["mimetype"], **fields)

    def _video(self, src: str, tmp: str, prefix: str) -> dict:
        preview, thumb = os.path.join(tmp, "preview.mp4"), os.path.join(tmp, "thumb.jpg")
        _run(["ffmpeg", "-y", "-loglevel", "error", "-i", src, "-vf", "scale=-2:480", "-c:v", "libx264",
              "-preset", "veryfast", "-crf", "28", "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", preview])
        _run(["ffmpeg", "-y", "-loglevel", "error", "-ss", "00:00:05", "-i", src, "-frames:v", "1",
              "-vf", "scale=480:-2", thumb])
        self.s3.upload_file(preview, self.bucket, f"{prefix}/preview.mp4", ExtraArgs={"ContentType": "video/mp4"})
        self.s3.upload_file(thumb, self.bucket, f"{prefix}/thumb.jpg", ExtraArgs={"ContentType": "image/jpeg"})
        return {"preview_key": f"{prefix}/preview.mp4", "thumb_key": f"{prefix}/thumb.jpg",
                "preview_bytes": os.path.getsize(preview)}

    def _pdf(self, src: str, msg: dict) -> dict:
        text = _run(["pdftotext", "-layout", "-enc", "UTF-8", src, "-"], capture=True)
        snippet = " ".join(text.split())[:SEARCH_TEXT_LIMIT]
        self.store.set_current(msg["course_id"], msg["key"], search_text=snippet.lower())
        return {"text_chars": len(text)}


def _run(cmd: list[str], capture: bool = False) -> str:
    try:
        out = subprocess.run(cmd, check=True, capture_output=True, text=capture, timeout=6 * 3600)
    except subprocess.CalledProcessError as e:
        raise PermanentError(f"{cmd[0]} failed: {(e.stderr or '')[-300:]}") from e
    return out.stdout if capture else ""


def main() -> int:
    s = settings()
    Loop(s.process_queue_url, MediaProcessor(Store(s.table), boto3.client("s3"), s.bucket, s.work_dir),
         "media", visibility=900).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
