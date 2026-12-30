"""Where the hub gets its answers.

Two sources, in this order:

1. **The environment**, which is how W4VE hands over what somebody answered
   during `w4ve configure`: `W4VE_PUBLIC_URL`, `W4VE_DISCORD_TOKEN` and the
   rest. This is the path for anybody installing WaveChat from a package.
2. **`config.json` next to this file**, which is how MineWave has been running
   it since August and must keep working. Nothing here breaks a machine that
   already has one.

Everything that used to be an absolute path of somebody else's server lives
here now, with a default that makes sense rather than a default that only makes
sense on the Hetzner. That is the whole difference between a piece and a thing
one person can run.
"""

import json
import os
from pathlib import Path

BASE = Path(__file__).resolve().parent
# The server folder, so a path somebody wrote in w4ve.toml (`server/whitelist.json`)
# means what they meant, whatever this process's working directory happens to be.
ROOT = Path(os.environ.get("W4VE_SERVER_ROOT") or BASE.parent).resolve()
# Where data goes when nobody says otherwise: beside the code, not in
# /usr/share/nginx or inside a Pterodactyl volume.
DATA = Path(os.environ.get("W4VE_DATA_DIR") or (BASE.parent / "data")).resolve()


def under_root(value):
    """A relative path is relative to the server, never to the cwd.

    Getting this wrong is the quiet kind of wrong: the whitelist is simply not
    found, so nobody is allowed in and nothing says why."""
    path = Path(value)
    return path if path.is_absolute() else (ROOT / path)

_FILE = {}
for candidate in (BASE / "config.json", BASE.parent / "config.json"):
    if candidate.exists():
        try:
            _FILE = json.loads(candidate.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise SystemExit("config.json is not valid JSON: %s" % exc)
        break


def _raw(name, legacy=None, default=None):
    """The environment wins, then config.json, then the default."""
    value = os.environ.get("W4VE_" + name.upper())
    if value not in (None, ""):
        return value
    for key in ([legacy] if isinstance(legacy, str) else (legacy or [])):
        if _FILE.get(key) not in (None, ""):
            return _FILE[key]
    return default


def text(name, legacy=None, default=""):
    return str(_raw(name, legacy, default) or "")


def flag(name, legacy=None, default=False):
    value = _raw(name, legacy, default)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("true", "yes", "on", "1")


def number(name, legacy=None, default=0):
    try:
        return int(str(_raw(name, legacy, default)).strip())
    except (TypeError, ValueError):
        return default


def folder(name, legacy=None, default=None):
    """A directory, made if it is not there yet."""
    value = _raw(name, legacy, None)
    path = Path(value) if value else Path(default)
    path.mkdir(parents=True, exist_ok=True)
    return path


def listing(name, legacy=None):
    value = _raw(name, legacy, "")
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return [part.strip() for part in str(value).split(",") if part.strip()]


def size(name, legacy=None, default="2G"):
    raw = str(_raw(name, legacy, default) or default).strip().lower().replace("b", "")
    units = {"k": 1024, "m": 1024 ** 2, "g": 1024 ** 3, "t": 1024 ** 4}
    unit = units.get(raw[-1:]) if raw else None
    try:
        return int(float(raw[:-1] if unit else raw) * (unit or 1))
    except ValueError:
        return 0


# --------------------------------------------------------------- the answers

# Where players' clients reach this hub. The one thing that has no sensible
# default: it is a name somebody has to own.
PUBLIC_URL = text("public_url").rstrip("/")

# Provisioned by W4VE; this is a service credential, never a player's bearer.
NATIVE_CHAT_ENABLED = flag("native_chat", default=False)
COMMUNITY = text("community")
IDENTITY_TOKEN = text("identity_token")
IDENTITY_ADDRESS = text("identity_address")
PAIRING_CONFIG = text("pairing_config")
CHAT_DB = DATA / "wavechat-core.sqlite3"
EVENTS_TOKEN = text("events_token")
EVENTS_ADDRESS = text("events_address")
# Explicit routing for captured public game chat. Empty keeps the consumer off;
# no inference that every channel shared by an instance has the same audience.
CAPTURE_CHANNEL = text("capture_channel")
CAPTURE_DB = DATA / "wavechat-capture.sqlite3"

# Who is allowed. Two independent gates, and both are on by default:
#   - a real Mojang session, proved by the client joining a session server;
#   - being on the server's whitelist.
# The whitelist path is worked out from the server W4VE already knows about,
# instead of being an absolute path into somebody's Pterodactyl volume.
_whitelist_path = text("whitelist_path", "whitelist_path", "auto")
if _whitelist_path == "auto":
    # The runtime knows the game's cwd; the service must not infer it from
    # its own cwd or read W4VE's private config/state. Keep the historical
    # standalone layout when running outside a managed W4VE environment.
    _game_dir = os.environ.get("W4VE_GAME_DIR")
    WHITELIST = (under_root(_game_dir) / "whitelist.json" if _game_dir
                 else ROOT / "server/whitelist.json")
else:
    WHITELIST = under_root(_whitelist_path)
REQUIRE_WHITELIST = flag("require_whitelist", default=True)
# Beside the whitelist: Minecraft's own list of operators.
OPS = WHITELIST.with_name("ops.json")

MEDIA_DIR = folder("media_dir", "media_dir", DATA / "media")
MUSIC_DIR = folder("music_dir", "music_dir", DATA / "music")
EMOTE_DIR = folder("emote_dir", "emote_dir", DATA / "emotes")
CLIENT_DIR = folder("client_dir", "client_dir", DATA / "client")

ALBUM_DIR = folder("album_dir", "album_dir", DATA / "album")
ALBUM_DB = DATA / "wavechat-album.sqlite3"

DM_DB = Path(text("dm_db_path", "dm_db_path", str(DATA / "wavechat-dms.sqlite3")))
MUSIC_DB = Path(text("music_db", "db", str(DATA / "music.db")))

# What this hub offers. A capability that is off is not a broken button in the
# client: the client asks, and hides what is not there.
# Music is two things with very different bills. Jams (who is playing what, at
# which second, in which room) are a few bytes a beat, so they are on unless
# turned off: each player fetches the song on their own computer. Keeping the
# songs HERE as well (a cache in gigabytes, and a yt-dlp that YouTube blocks
# from datacentre addresses) is the expensive half, off unless asked for.
# A hub that had `music` switched on before this split meant both, so an
# explicit yes keeps the cache it always had.
_MUSIC_SAID = _raw("music") not in (None, "")
MUSIC_ENABLED = flag("music", default=True)
MUSIC_CACHE = MUSIC_ENABLED and flag("music_cache", default=_MUSIC_SAID and MUSIC_ENABLED)
# Off unless asked for: it needs a translation model on this machine.
TRANSLATION_ENABLED = flag("translation", default=False)
DM_ENABLED = flag("dms", default=True)
UPLOAD_ENABLED = flag("uploads", default=True)

MEDIA_KEEP_DAYS = number("media_keep_days", "media_keep_days", 7)
# Chat older than this is forgotten once a day (hub/retention.py); 0 keeps it all.
CHAT_KEEP_DAYS = number("chat_keep_days", default=90)
MUSIC_QUOTA = size("music_quota", "music_quota", "2G")

# Discord, all optional: without a token this hub simply has no bridge, and
# everything else still works.
DISCORD_TOKEN = text("discord_token", "discord_token")
DISCORD_GUILD = text("discord_guild", "discord_guild")
DISCORD_CHANNEL = text("discord_channel", "channel_for_chat")
DISCORD_MEDIA_ROLES = listing("discord_media_roles", "media_roles")
DISCORD_ENABLED = bool(DISCORD_TOKEN and DISCORD_CHANNEL)

# Tools it shells out to. Named, never assumed to be at one absolute path.
YTDLP = text("ytdlp", "ytdlp", "yt-dlp")
FFMPEG = text("ffmpeg", "ffmpeg", "ffmpeg")
COOKIES = Path(text("cookies", "cookies")) if text("cookies", "cookies") else None
AUDIO_QUALITY = text("audio_quality", "audio_quality", "6")

# The old listener that talks to the MineWave bot. Empty on a fresh install,
# which is what makes the Discord half optional.
BOT_HOST = text("bot_host", "bot_container_uuid")
BOT_PORT = number("bot_port", "bot_port", 8100)
_secret_path = text("bot_secret_path", "bot_secret_path")
BOT_SECRET = ""
if _secret_path and Path(_secret_path).exists():
    BOT_SECRET = Path(_secret_path).read_text(encoding="utf-8").strip()
BOT_SECRET = text("bot_secret") or BOT_SECRET

# El secreto con el que el servidor de Minecraft firma quien es cada jugador
# (ver hub/vouch.py). Vacio = este hub no acepta notas firmadas y todo el mundo
# pasa por el baile de Mojang, que es como funcionaba antes de que existiera.
_upload_secret_path = text("upload_secret_path", "upload_secret_path")
UPLOAD_SECRET = ""
if _upload_secret_path and Path(_upload_secret_path).exists():
    UPLOAD_SECRET = Path(_upload_secret_path).read_text(encoding="utf-8").strip()
UPLOAD_SECRET = text("upload_secret") or UPLOAD_SECRET

USER_AGENT = "WaveChat hub (https://github.com/CodeW4VE/WaveChat)"
SESSION_URL = "https://sessionserver.mojang.com/session/minecraft/hasJoined"


def capabilities():
    """What this hub can do, as the client will be told."""
    return {
        "upload": UPLOAD_ENABLED,
        "media": bool(MEDIA_DIR),
        "album": UPLOAD_ENABLED,
        "dm": DM_ENABLED,
        "music": MUSIC_ENABLED,
        # Said as the exception so an older client, or an older hub that never
        # said anything, keeps meaning "songs are kept here".
        "music_no_cache": MUSIC_ENABLED and not MUSIC_CACHE,
        "emotes": any(EMOTE_DIR.iterdir()) if EMOTE_DIR.is_dir() else False,
        "discord": DISCORD_ENABLED,
    }


def problems():
    """What is wrong before anybody uses it, said in words.

    Printed at startup and answered by `/health`, because the failures this
    catches (no public url, a whitelist that is not there, no ffmpeg) all look
    identical from the game: nothing happens.
    """
    import shutil

    out = []
    if not PUBLIC_URL:
        out.append("no public address set: clients have nowhere to fetch from "
                   "(w4ve configure wavechat-server)")
    if REQUIRE_WHITELIST and not WHITELIST.exists():
        out.append("the whitelist is not at %s, so nobody will be allowed in "
                   "(set whitelist_path, or turn require_whitelist off)"
                   % WHITELIST)
    if MUSIC_CACHE:
        for tool in (YTDLP, FFMPEG):
            if not shutil.which(tool) and not Path(tool).exists():
                out.append("the music cache is on and %s is not on this machine" % tool)
    return out
