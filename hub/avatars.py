"""Bust avatars for the Discord webhook, like MineWave's Manke has always shown.

The bridge used to hand Discord `mc-heads.net/avatar/<name>/64`: a flat face.
MineWave's chat in Discord shows a bust (head and shoulders, isometric), and the
admin noticed the difference (4-nov). The render services are not reliable
from a datacenter (mc-heads answers a Cloudflare challenge, crafatar and visage
hand out the default skin when their own Mojang lookup fails), so the hub draws
the bust itself from the skin Mojang serves, keeps it for a few hours, and
Discord fetches it from the hub's own address.
"""
import base64
import json
import re
import time
import urllib.request
from pathlib import Path

from . import config

NAME = re.compile(r"^[A-Za-z0-9_]{1,16}$")
UUID = re.compile(r"^[0-9a-fA-F]{32}$|^[0-9a-fA-F-]{36}$")
KEEP_SECONDS = 6 * 3600
# 20-dic, security review: the route is public and asked nothing, so any
# name made the hub ask Mojang up to four times (10 s each, in the threads the
# other routes share) and keep a file forever. Now it draws only the players
# it put in a Discord message itself; anyone else gets what is already here,
# or the plain face, without a single outside request.
WANT_SECONDS = 24 * 3600
_wanted = {}
UA = {"User-Agent": "WaveChat-hub/1.1 (avatars)"}
LOOKUPS = ("https://api.mojang.com/users/profiles/minecraft/%s",
           "https://api.minecraftservices.com/minecraft/profile/lookup/name/%s")
PROFILE = "https://sessionserver.mojang.com/session/minecraft/profile/%s"


def folder():
    path = Path(config.DATA) / "avatars"
    path.mkdir(parents=True, exist_ok=True)
    return path


def valid(key):
    return bool(NAME.match(key) or UUID.match(key))


def _get(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=10) as response:
        return response.read()


def _uuid(key):
    if UUID.match(key):
        return key.replace("-", "")
    for url in LOOKUPS:  # the first one rate limits often
        try:
            found = json.loads(_get(url % key)).get("id")
            if found:
                return found
        except (OSError, ValueError):
            continue
    return None


def _skin(uuid):
    profile = json.loads(_get(PROFILE % uuid))
    for prop in profile.get("properties", []):
        if prop.get("name") == "textures":
            skin = json.loads(base64.b64decode(prop["value"])).get("textures", {}).get("SKIN")
            if not skin or not skin.get("url"):
                return None
            data = _get(skin["url"].replace("http://", "https://", 1))
            slim = (skin.get("metadata") or {}).get("model") == "slim"
            return (data, slim) if data[:8] == b"\x89PNG\r\n\x1a\n" else None
    return None


def bust(key):
    """Path of a PNG bust for a player name or uuid, or None (the caller falls back)."""
    if not valid(key):
        return None
    path = folder() / (key.lower() + ".png")
    if path.is_file() and time.time() - path.stat().st_mtime < KEEP_SECONDS:
        return path
    if _wanted.get(key.lower(), 0) < time.time():
        return path if path.is_file() else None
    try:
        uuid = _uuid(key)
        got = _skin(uuid) if uuid else None
        if got is None:
            return path if path.is_file() else None  # an older one beats none
        from .skinbust import render_bust
        image = render_bust(got[0], got[1])
        temporary = path.with_suffix(".tmp")
        image.save(temporary, "PNG")
        temporary.replace(path)
        return path
    except Exception:
        return path if path.is_file() else None


def url_for(key, fallback):
    """What the webhook gets: the hub's own bust when it has an address, else `fallback`."""
    public = (config.PUBLIC_URL or "").rstrip("/")
    if public and valid(key or ""):
        now = time.time()
        if len(_wanted) > 5000:
            for old in [k for k, until in _wanted.items() if until < now]:
                _wanted.pop(old, None)
        _wanted[key.lower()] = now + WANT_SECONDS
        return "%s/v1/avatars/%s.png" % (public, key)
    return fallback
