"""The WaveChat hub: one process, one thing to install.

Until today this was two systemd units put on a machine by hand, `mw-upload`
and `mw-music`, plus a chunk of code injected into somebody else's Discord bot.
Whoever wanted to run WaveChat had to be the person who built it.

So: one process. The two halves keep their own modules, because they are two
different jobs and mixing 750 lines of upload with 1300 of music helps nobody,
but they are mounted into one application, started once, watched once by the
W4VE guardian, and configured in one place.

What Discord used to be the centre of, it is now a guest of. The hub works with
no Discord at all: uploads from the game, private messages, music and emotes do
not need it. The bridge is what needs it, and the bridge is optional.

Run it with:  uvicorn hub.main:app --host 127.0.0.1 --port 8792
"""

import json
import logging
import re
import sys
import time
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse, PlainTextResponse

from . import config
from .native import from_config


class ReadinessAccessFilter(logging.Filter):
    def filter(self, record):
        args = record.args
        return not (isinstance(args, tuple) and len(args) == 5
                    and args[1] == 'GET' and args[2] == '/ready'
                    and str(args[0]).startswith(('127.0.0.1:', '[::1]:')))


logging.getLogger('uvicorn.access').addFilter(ReadinessAccessFilter())

app = FastAPI(title="WaveChat hub", docs_url=None, redoc_url=None)
STARTED = time.time()

VERSION = "1.1.1"

# Everything that is not a static file lives under one prefix, so the public
# side is one proxy line instead of the fifteen `location` blocks this needed
# when each endpoint was added to nginx as it was written.
API = "/v1/api"

NATIVE, NATIVE_PROBLEM = from_config(config)
if NATIVE is not None:
    app.include_router(NATIVE.router)
    app.include_router(NATIVE.link_router)
    app.include_router(NATIVE.community_router)

    @app.on_event("startup")
    async def _start_native_capture():
        NATIVE.start_capture()
        NATIVE.start_binding()

    @app.on_event("shutdown")
    async def _stop_native_capture():
        from starlette.concurrency import run_in_threadpool
        await run_in_threadpool(NATIVE.stop_capture)


def native_status():
    if NATIVE is not None:
        return NATIVE.status()
    return {"ready": False, "problem": NATIVE_PROBLEM}


def live_capabilities(status):
    return {**config.capabilities(), "native_chat": status["ready"], "translate": TRANSLATION is not None}


# Translation is a piece of its own (hub/translate.py): it starts only when the
# operator turned it on, on a hub with native chat (it needs a player session),
# and with its engine installed. Without any of that, nothing changes.
TRANSLATION, TRANSLATION_PROBLEM = None, ""
if NATIVE is not None and config.TRANSLATION_ENABLED:
    try:
        from .translate import Service, create_router as create_translation_router, native_authenticator
        from .translate_engines import ArgosEngine
        TRANSLATION = Service(ArgosEngine())
        app.include_router(create_translation_router(TRANSLATION, native_authenticator(NATIVE.authority)))

        @app.on_event("startup")
        async def _translation_models():
            # Off the event loop and once: a first start downloads the models.
            import threading
            from .translate_engines import ensure_argos_models
            def fetch():
                try:
                    print("[wavechat] translation ready for %s" % ensure_argos_models())
                except Exception as error:  # noqa: BLE001 - say it, translation answers "unsupported"
                    print("[wavechat] translation models could not be fetched: %s" % error)
            threading.Thread(target=fetch, name="wavechat-translation-models", daemon=True).start()
    except Exception as error:      # noqa: BLE001 - say why, keep the hub up
        TRANSLATION = None
        TRANSLATION_PROBLEM = "translation is on but its engine is not ready: %s" % error
        print("[wavechat] " + TRANSLATION_PROBLEM)

# The upload half carries images, screenshots, private messages and friends,
# and it is on unless somebody turned it off.
if config.UPLOAD_ENABLED or config.DM_ENABLED:
    from . import upload
    app.include_router(upload.app, prefix=API)

# The music half is off by default on purpose. It is the most expensive part of
# WaveChat to keep alive (a cache measured in gigabytes and a YouTube that
# blocks datacentre addresses), and a small server should not inherit that
# problem just by installing a chat mod.
if config.MUSIC_ENABLED:
    from . import music
    app.include_router(music.app, prefix=API)


# The Discord bridge, which is a guest here and not the centre. It starts
# only if there is a token, and a hub with no bridge is a hub that works.
BRIDGE = None
if config.DISCORD_ENABLED:
    from . import bridge as bridge_module

    @app.on_event("startup")
    async def _start_bridge():
        global BRIDGE
        # Account links ride on native chat's W4VE client: without it, /link
        # has nothing to prove the Minecraft half with, so it is not offered.
        BRIDGE = bridge_module.Bridge(links=NATIVE.authority if NATIVE is not None else None)
        if NATIVE is not None and NATIVE.channels:
            # A community: Discord talks to every server through the store.
            BRIDGE.native = NATIVE
            NATIVE.discord_bridge = True
        await BRIDGE.start()


def client_index(index, public_url):
    """W4VE's record of the client jars, in the form the mod has always read.

    W4VE writes {"minecraft": {"1.21": {"version", "file", "sha256"}}} beside
    the jars, from what it installed; the mod (and `w4ve join`) read
    {"1.21": {"version", "url", "sha256"}} with an address they can fetch.
    Only this hub knows its public address, so it is written here.
    """
    out = {}
    for mc, entry in (index.get("minecraft") or {}).items():
        name = str(entry.get("file", ""))
        if not re.fullmatch(r"[A-Za-z0-9_.+-]{1,128}\.jar", name):
            continue
        out[mc] = {"version": str(entry.get("version", "")), "sha256": str(entry.get("sha256", "")),
                   "url": public_url.rstrip("/") + "/dl/" + name}
    return out


def _client_folder():
    return Path(config.ROOT) / "w4ve" / "client"


def _client_record():
    try:
        return json.loads((_client_folder() / "latest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


@app.get("/dl/latest.json")
def latest_client():
    """Which WaveChat jar goes with which Minecraft, for the mod and for `w4ve join`."""
    record = _client_record()
    if record is None or not config.PUBLIC_URL:
        return JSONResponse({"error": "no client jars here"}, status_code=404)
    return JSONResponse(client_index(record, config.PUBLIC_URL), headers={"Cache-Control": "max-age=300"})


@app.get("/dl/{name}")
def client_jar(name: str):
    """A jar the index lists, and nothing else from that folder."""
    from fastapi.responses import FileResponse
    record = _client_record() or {}
    listed = {str(entry.get("file")) for entry in (record.get("minecraft") or {}).values()}
    path = _client_folder() / name
    if name not in listed or not path.is_file():
        return JSONResponse({"error": "not here"}, status_code=404)
    return FileResponse(path, media_type="application/java-archive")


# The piece declares these folders as served by the web server itself, and
# `w4ve http` writes that config. With a plain reverse proxy in front (Caddy,
# a Cloudflare tunnel, an nginx `location /`), every picture was a 404 and the
# player saw "image failed" (4-nov, real test). The hub serves them too.
SAFE_FILE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")


def _serve_from(folder, name, cache="public, max-age=31536000, immutable"):
    from fastapi.responses import FileResponse
    if not folder or not SAFE_FILE.match(name or "") or ".." in name:
        return JSONResponse({"error": "not here"}, status_code=404)
    base = Path(folder).resolve()
    path = (base / name).resolve()
    if base not in path.parents or not path.is_file():
        return JSONResponse({"error": "not here"}, status_code=404)
    return FileResponse(path, headers={"Cache-Control": cache})


@app.get("/v1/media/{name}")
def media_file(name: str):
    return _serve_from(config.MEDIA_DIR, name)


@app.get("/v1/album/{name}")
def album_file(name: str):
    return _serve_from(config.ALBUM_DIR, name)


@app.get("/v1/music/{name}")
def music_file(name: str):
    if not config.MUSIC_CACHE:
        return JSONResponse({"error": "this server does not keep songs"}, status_code=404)
    return _serve_from(config.MUSIC_DIR, name)


@app.get("/v1/emotes/{name}")
def emote_file(name: str):
    return _serve_from(config.EMOTE_DIR, name, cache="public, max-age=300")


@app.get("/v1/avatars/{name}")
def avatar(name: str):
    """The bust Discord shows beside a player's message, drawn here from their skin."""
    from fastapi.responses import FileResponse, RedirectResponse
    from . import avatars
    key = name[:-4] if name.endswith(".png") else name
    path = avatars.bust(key) if avatars.valid(key) else None
    if path is None:
        # Never a broken image in Discord: the plain face, as before.
        return RedirectResponse("https://mc-heads.net/avatar/%s/64" % (key if avatars.valid(key) else "MHF_Steve"))
    return FileResponse(path, media_type="image/png", headers={"Cache-Control": "max-age=3600"})


@app.get("/v1/discord-avatars/{discord_id}")
def discord_avatar(discord_id: str):
    """The Discord picture of someone whose lines reach the game, for the [dc] line."""
    from . import discord_avatars
    url = discord_avatars.get(discord_id)
    if url is None:
        return JSONResponse({"error": "unknown"}, status_code=404)
    return JSONResponse({"url": url}, headers={"Cache-Control": "max-age=600"})


@app.get("/hello")
def hello():
    """What this hub is and what it can do, for the client that just joined.

    This is the endpoint that makes WaveChat a piece rather than one server's
    private setup: the client stops carrying a hardcoded address and asks
    whichever server it is on. Capabilities are here so the mod can hide what
    this server does not have instead of showing buttons that do nothing.
    """
    status = native_status()
    endpoints = {
        "upload": API + "/upload", "music": API + "/music",
        "media": "/v1/media/", "music_files": "/v1/music/",
        "emotes": "/v1/emotes/manifest.json", "client": "/dl/latest.json",
    }
    if status["ready"]:
        endpoints["chat"] = "/v2/chat"
        endpoints["link"] = "/v2/link"
    return {
        "software": "wavechat-hub",
        "version": VERSION,
        "public_url": config.PUBLIC_URL,
        "capabilities": live_capabilities(status),
        "native_chat": status,
        # Where the halves live, said rather than assumed, so a hub behind a
        # different path prefix does not need the client to guess.
        # Said rather than assumed. The client used to carry these five
        # addresses hardcoded, which is exactly why it could only ever talk to
        # one server in the world.
        "endpoints": endpoints,
    }


def health_payload():
    """Configuration and native dependency status, shared by both probes."""
    trouble = config.problems()
    status = native_status()
    if config.NATIVE_CHAT_ENABLED and not status["ready"]:
        trouble.append(status["problem"])
    answer = {
        "ok": not trouble,
        "uptime": int(time.time() - STARTED),
        "problems": trouble,
        "capabilities": live_capabilities(status),
        "native_chat": status,
    }
    if BRIDGE is not None:
        answer["bridge"] = BRIDGE.state()
    return answer


@app.get("/health")
def health():
    """Liveness stays 200 so diagnostics remain available during degradation."""
    return JSONResponse(health_payload())


@app.get("/ready")
def ready():
    """The guardian checks HTTP status, so unavailable dependencies need 503.

    This changes readiness only. The guardian keeps a living service running
    while its dependency recovers; it does not restart on a failed probe.
    """
    answer = health_payload()
    return JSONResponse(answer, status_code=200 if answer["ok"] else 503)


@app.get("/")
async def root():
    return PlainTextResponse(
        "WaveChat hub %s. Nothing to see here: this is the server half.\n"
        % VERSION)


def check():
    """Say at startup what `/health` would say, so nobody has to ask."""
    trouble = config.problems()
    # 20-dic: community chat failing was only visible in /health, and the
    # log a person is told to read said nothing.
    if config.NATIVE_CHAT_ENABLED:
        try:
            status = native_status()
            if not status.get("ready"):
                trouble.append(status.get("problem") or "community chat is not ready")
        except Exception as error:  # a startup message must not stop the start
            trouble.append("community chat status unknown: %s" % error)
    for line in trouble:
        print("[wavechat] problem: %s" % line, file=sys.stderr)
    on = [name for name, value in config.capabilities().items() if value]
    print("[wavechat] hub %s up, offering: %s" % (VERSION, ", ".join(on) or "nothing"),
          file=sys.stderr)
    return trouble


check()
