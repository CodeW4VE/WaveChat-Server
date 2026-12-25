#!/usr/bin/env python3
"""A video from Discord becomes its first seconds as a GIF called <hash>-v<seconds>.

With the real ffmpeg on a video made here (8 s), read as a local file: the
https-only rule is about where the URL comes from, not what ffmpeg can do.

    tools/test_video_preview.py
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("W4VE_DATA_DIR", tempfile.mkdtemp(prefix="video-data-"))

from hub import upload  # noqa: E402

failures = 0


def check(what, ok, detail=""):
    global failures
    print(("  ok    " if ok else "  FALLA ") + what + (("  -> " + repr(detail)) if detail and not ok else ""))
    if not ok:
        failures += 1


media = Path(tempfile.mkdtemp(prefix="video-media-"))
upload.MEDIA_DIR = media

if shutil.which(upload.config.FFMPEG) is None:
    print("  (sin ffmpeg: se salta la parte real)")
else:
    print("-- the real ffmpeg --")
    clip = media / "clip.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=30",
                    "-t", "8", "-pix_fmt", "yuv420p", str(clip)], check=True)
    gif, seconds = upload.video_gif(str(clip), protocols="file")
    check("it is a GIF", gif[:6] in (b"GIF87a", b"GIF89a"), gif[:6])
    check("and knows the whole video is 8 s", seconds == 8, seconds)
    name, w, h = upload.store(gif)
    check("480 wide at most", w <= 480 and h <= 480, (w, h))
    try:
        upload.video_gif(str(clip))
        check("a local file is refused by the https-only rule", False)
    except ValueError:
        check("a local file is refused by the https-only rule", True)

print("-- naming and the fallbacks --")
check("a host that is not Discord is never handed to ffmpeg",
      upload.store_video("https://evil.example/x.mp4") is None)
check("nor a local path", upload.store_video("file:///etc/passwd") is None)

tiny_gif = (b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x00\x00\x00\x00\x00"
            b",\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;")
with mock.patch.object(upload, "video_gif", lambda url: (tiny_gif, 25)):
    stored = upload.store_video("https://cdn.discordapp.com/attachments/1/2/clip.mov")
# One frame is stored as a PNG, like any still picture; the suffix is what counts.
check("the preview is called <hash>-v25.<ext>",
      stored is not None and re.fullmatch(r"[0-9a-f]{16}-v25\.(gif|png|webp)", stored[0]), stored)
check("and it is in the media folder", stored is not None and (media / stored[0]).is_file())


def broken(url):
    raise ValueError("ffmpeg could not read the video")


with mock.patch.object(upload, "video_gif", broken), \
        mock.patch.object(upload.httpx, "get", lambda url, **kw: SimpleNamespace(status_code=200, content=tiny_gif)):
    stored = upload.store_video("https://media.discordapp.net/attachments/1/2/clip.mov?ex=1")
check("without ffmpeg: Discord's still frame, as -v0", stored is not None and "-v0." in stored[0], stored)

with mock.patch.object(upload, "video_gif", broken), \
        mock.patch.object(upload.httpx, "get", lambda url, **kw: SimpleNamespace(status_code=404, content=b"")):
    check("and with neither, nothing (the [video] label still says it)",
          upload.store_video("https://cdn.discordapp.com/attachments/1/2/x.mov") is None)

print()
print("OK" if not failures else "%d FALLAN" % failures)
sys.exit(1 if failures else 0)
