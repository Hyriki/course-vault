import json
import shutil
import subprocess

import pytest

from coursevault.media import MediaProcessor
from coursevault.store import Store

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")


def test_video_becomes_preview_thumbnail_and_hls(aws, tmp_path):
    src = tmp_path / "lecture.mp4"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=25",
                    "-f", "lavfi", "-i", "sine=frequency=440", "-t", "20", "-c:v", "libx264", "-c:a", "aac",
                    "-shortest", str(src)], check=True)
    store = Store("coursevault", aws["ddb"], user="alice")
    sha = "b" * 64
    key = "1:9:/lecture.mp4"
    store.add_version(key, 1, sha, s3_key="courses/1/lecture.mp4", s3_version="null", size=1)
    aws["s3"].upload_file(str(src), "archive", "courses/1/lecture.mp4")
    MediaProcessor(lambda u: store, aws["s3"], "archive", str(tmp_path / "work"))({
        "user": "alice", "key": key, "course_id": 1, "mimetype": "video/mp4", "sha256": sha, "s3_key": "courses/1/lecture.mp4",
        "s3_version": "null", "version_sk": f"VER#{1:012d}#{sha}"})
    version = store.versions(key)[0]
    assert version["hls_key"] == f"users/alice/derived/{sha}/hls/index.m3u8"
    assert 19 <= float(version["duration_seconds"]) <= 21
    playlist = aws["s3"].get_object(Bucket="archive", Key=version["hls_key"])["Body"].read().decode()
    segments = [line for line in playlist.splitlines() if line.endswith(".ts")]
    assert len(segments) >= 3 and "#EXT-X-ENDLIST" in playlist
    for seg in segments:
        aws["s3"].head_object(Bucket="archive", Key=f"users/alice/derived/{sha}/hls/{seg}")
    preview = tmp_path / "preview.mp4"
    aws["s3"].download_file("archive", f"users/alice/derived/{sha}/preview.mp4", str(preview))
    probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                       "stream=height", "-of", "json", str(preview)], capture_output=True).stdout)
    assert probe["streams"][0]["height"] == 480
