"""Who wrote from Discord, as the small picture the game draws beside their [dc] line.

The bridge sees every Discord author (display_avatar) and remembers the URL here;
a native client asks /v1/discord-avatars/<id> for it. Kept apart from the
message itself on purpose: a message's fields are checked strictly by clients
already out there, and an extra one would make them drop the line.
Only Discord's own CDN addresses are kept: the client refuses anything else too.
"""
import json
import re
import threading
from pathlib import Path

from . import config

LIMIT = 2000
URL = re.compile(r"^https://cdn\.discordapp\.com/(?:avatars/[0-9]{1,20}|guilds/[0-9]{1,20}/users/[0-9]{1,20}/avatars|embed/avatars)/"
                 r"[A-Za-z0-9_]{1,40}\.png(?:\?size=[0-9]{1,4})?$")
ID = re.compile(r"^[0-9]{1,20}$")
_lock = threading.Lock()
_known = None
_stamp = None


def _file():
    return Path(config.DATA) / "discord-avatars.json"


def _load():
    # Read again when the file changed underneath (a maintenance command, another worker).
    global _known, _stamp
    try:
        stamp = _file().stat().st_mtime_ns
    except OSError:
        stamp = None
    if _known is None or stamp != _stamp:
        _stamp = stamp
        try:
            data = json.loads(_file().read_text(encoding="utf-8"))
            _known = {k: v for k, v in data.items() if ID.match(k) and isinstance(v, str) and URL.match(v)}
        except (OSError, ValueError, AttributeError):
            _known = {}
    return _known


def url_of_user(user):
    """Small static PNG, like the old bridge (wavechat_events.avatar_of)."""
    try:
        return str(user.display_avatar.with_format("png").with_size(32).url)
    except Exception:  # noqa: BLE001 - no picture is fine
        return ""


def remember(discord_id, url):
    discord_id = str(discord_id)
    if not ID.match(discord_id) or not url or not URL.match(url):
        return
    with _lock:
        known = _load()
        if known.get(discord_id) == url:
            return
        known.pop(discord_id, None)
        known[discord_id] = url
        while len(known) > LIMIT:
            known.pop(next(iter(known)))
        try:
            path = _file()
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(known), encoding="utf-8")
            tmp.replace(path)
            global _stamp
            _stamp = path.stat().st_mtime_ns
        except OSError:
            pass


def get(discord_id):
    discord_id = str(discord_id)
    if not ID.match(discord_id):
        return None
    with _lock:
        return _load().get(discord_id)
