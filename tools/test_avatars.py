"""Avatars: the hub only asks Mojang for players it announced itself (20-dic)."""
from pathlib import Path
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from hub import avatars, config  # noqa: E402

failures = 0


def check(label, ok, detail=""):
    global failures
    print(("  ok    " if ok else "  FALLA ") + label + ("" if ok else "  " + repr(detail)))
    failures += 0 if ok else 1


work = Path(tempfile.mkdtemp(prefix="wavechat-avatars-"))
config.DATA = work
config.PUBLIC_URL = "https://chat.example.com"
asked = []


def fake_get(url):
    asked.append(url)
    raise OSError("no network in this test")


avatars._get = fake_get

print("-- a stranger asking for random names --")
for name in ("Notch", "jeb_", "Dinnerbone", "a" * 16):
    check("%s: no outside request" % name, avatars.bust(name) is None and not asked, asked)
check("and nothing written", not any((work / "avatars").glob("*")))

print("-- a player the bridge put in a Discord message --")
url = avatars.url_for("TVTvirus", "fallback")
check("the webhook gets the hub's own address", url == "https://chat.example.com/v1/avatars/TVTvirus.png", url)
avatars.bust("tvtvirus")
check("now the hub tries Mojang for that one", asked and "TVTvirus".lower() in asked[0].lower(), asked)

print("-- a bust already drawn is served without asking --")
asked.clear()
(work / "avatars" / "pyra.png").write_bytes(b"png")
check("fresh file, no request", avatars.bust("Pyra") == work / "avatars" / "pyra.png" and not asked, asked)
old = time.time() - avatars.KEEP_SECONDS - 10
import os  # noqa: E402
os.utime(work / "avatars" / "pyra.png", (old, old))
check("stale file of a stranger: served as it is, no request",
      avatars.bust("Pyra") == work / "avatars" / "pyra.png" and not asked, asked)

print("%d FALLAN" % failures if failures else "TODO BIEN")
sys.exit(1 if failures else 0)
