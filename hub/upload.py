"""WaveChat upload backend: recibe imagenes mandadas desde Minecraft.

Es una ruta del hub, que corre como un servicio bajo el guardian de W4VE.
La direccion publica y el resto de la configuracion salen de `config`, o sea
de lo que contesto `w4ve configure`.

(Nacio como una unit de systemd propia atada a una maquina concreta; queda
dicho porque `config.py` todavia sabe leer aquel `config.json`.)

Como se prueba quien sube, que es lo unico delicado de todo esto. Hay dos
caminos y el detalle esta en `vouch.py`:

1. **El servidor lo dice y lo firma.** Si comparte un secreto con nosotros, el
   servidor donde el jugador esta jugando manda una nota corta diciendo quien
   es. Ya lo sabe: esta CONECTADO. Ni se le pregunta a Mojang ni se mira la
   whitelist, porque estar conectado es una respuesta mas fuerte que estar en
   una lista.
2. **El baile de Mojang**, para los servidores que no tienen el companion. El
   mod inventa un `serverId` al azar y se une con el a los servidores de sesion,
   igual que al entrar a un servidor premium; aca le preguntamos a Mojang quien
   se unio con ese id. Ahi si hace falta ademas estar en la whitelist: si no,
   cualquiera con Minecraft comprado podria subir lo que quisiera a nuestro
   dominio.
"""
import hashlib
import io
import json
import os
import re
import secrets
import subprocess
import time
from pathlib import Path

import httpx
from fastapi import APIRouter, Form, UploadFile
from fastapi.responses import JSONResponse, PlainTextResponse
from starlette.concurrency import run_in_threadpool

from . import config
from .album_store import AlbumStore
from .dm_store import DmStore, clean_uuid
# Importado por su nombre porque el campo del formulario tambien se llama
# `vouch`: un modulo tapado por un parametro es un AttributeError esperando.
from .vouch import verify as verify_note

BASE = Path(__file__).resolve().parent

# Everything that used to be an absolute path into one particular machine now
# comes from `config`, which reads what `w4ve configure` answered.
MEDIA_DIR = config.MEDIA_DIR
WHITELIST = config.WHITELIST
BOT_UUID = config.BOT_HOST
BOT_PORT = config.BOT_PORT
BOT_SECRET = config.BOT_SECRET
DM_STORE = DmStore(str(config.DM_DB))
ALBUM = AlbumStore(str(config.ALBUM_DB), str(config.ALBUM_DIR))

SESSION_URL = config.SESSION_URL
UA = config.USER_AGENT

MAX_BYTES = 8 * 1024 * 1024
IMG_MAX_DIM = 1280
# The album keeps screenshots to look at later, not to fit in a chat line.
ALBUM_MAX_DIM = 1920
GIF_MAX_DIM = 480
GIF_MAX_FRAMES = 60
JPEG_QUALITY = 88
# Lo que cabe comodo en una linea de chat sin empujar la imagen fuera de pantalla.
CAPTION_MAX = 200
# PNG esta por los APNG. MPO (JPEG multi-imagen) queda fuera a proposito.
ANIMATED_FORMATS = ("GIF", "WEBP", "PNG")

# Cuantas imagenes puede mandar una misma persona. Generoso para el uso normal,
# suficiente para que un arrebato no llene el disco.
RATE_PER_MINUTE = 4
RATE_PER_DAY = 60
ALBUM_PER_DAY = 200

# Everything `action` may say past the login. An action this hub does not know
# is refused: a newer client's "add to album" once fell through to the upload
# and put in public chat a picture nobody had sent there.
ACTIONS = ("", "channels", "members", "edit", "album_list", "album_add", "album_delete")

# A router and not an application: this half is mounted into the one
# process of `hub.main`, which is what makes WaveChat one thing to
# install rather than two units somebody has to remember.
app = APIRouter()

# uuid -> lista de instantes (se poda sola)
_recent: dict[str, list[float]] = {}
_album_recent: dict[str, list[float]] = {}

# Token corto de sesion: el handshake de Mojang se hace una vez, no cada poll.
# Se pierde al reiniciar el backend y el cliente simplemente vuelve a autenticarse.
_dm_sessions: dict[str, tuple[str, str, float]] = {}
_dm_recent: dict[str, list[float]] = {}
_friend_recent: dict[str, list[float]] = {}
DM_SESSION_TTL = 12 * 3600


# The same picture from the same player twice in a row is the client sending
# it twice (two compose windows stacked, Enter pressed again): the second one
# is not handed out again. Key (uuid, content, channel): the same picture to
# another Discord channel is another send. Seen on MineWave on 13-dic.
DUPLICATE_WINDOW = 30
_sent_recently: dict[tuple[str, str, str], float] = {}


def duplicate_upload(uuid: str, content: str, channel: str = "", now=None) -> bool:
    now = time.time() if now is None else now
    for key, when in list(_sent_recently.items()):
        if now - when > DUPLICATE_WINDOW:
            _sent_recently.pop(key, None)
    key = (uuid, content, channel)
    if key in _sent_recently:
        return True
    _sent_recently[key] = now
    return False


def forget_upload(uuid: str, content: str, channel: str = "") -> None:
    """A send that failed is not a duplicate of the retry."""
    _sent_recently.pop((uuid, content, channel), None)


def rate_ok(uuid: str) -> bool:
    now = time.time()
    hits = [t for t in _recent.get(uuid, []) if now - t < 86400]
    if len([t for t in hits if now - t < 60]) >= RATE_PER_MINUTE:
        return False
    if len(hits) >= RATE_PER_DAY:
        return False
    hits.append(now)
    _recent[uuid] = hits
    return True


def album_rate_ok(uuid: str) -> bool:
    now = time.time()
    hits = [t for t in _album_recent.get(uuid, []) if now - t < 86400]
    if len([t for t in hits if now - t < 60]) >= 20 or len(hits) >= ALBUM_PER_DAY:
        return False
    hits.append(now)
    _album_recent[uuid] = hits
    return True


def operators():
    """UUIDs of the server's operators, who may delete anybody's album pictures."""
    try:
        return [str(e.get("uuid", "")) for e in json.loads(config.OPS.read_text(encoding="utf-8"))]
    except (OSError, ValueError, AttributeError, TypeError):
        return []


def album_url():
    return config.PUBLIC_URL + "/v1/album/"


def dm_rate_ok(uuid: str) -> bool:
    now = time.time()
    hits = [t for t in _dm_recent.get(uuid, []) if now - t < 86400]
    if len([t for t in hits if now - t < 60]) >= 30 or len(hits) >= 300:
        return False
    hits.append(now)
    _dm_recent[uuid] = hits
    return True


def friend_rate_ok(uuid: str) -> bool:
    now = time.time()
    hits = [t for t in _friend_recent.get(uuid, []) if now - t < 86400]
    if len([t for t in hits if now - t < 60]) >= 10 or len(hits) >= 50:
        return False
    hits.append(now)
    _friend_recent[uuid] = hits
    return True


def dm_session(token: str):
    entry = _dm_sessions.get(str(token or ""))
    if entry is None or entry[2] < time.time():
        _dm_sessions.pop(str(token or ""), None)
        return None
    # Sesion deslizante: mientras el cliente siga conectado no expira en mitad
    # de una conversacion. Nunca se persiste en disco.
    renewed = (entry[0], entry[1], time.time() + DM_SESSION_TTL)
    _dm_sessions[token] = renewed
    return renewed[:2]


def dm_message_payload(row):
    return {
        "id": int(row["id"]),
        "senderUuid": row["sender_uuid"],
        "senderName": row["sender_name"],
        "recipientUuid": row["recipient_uuid"],
        "recipientName": row["recipient_name"],
        "body": row["body"],
        "created": int(row["created_ms"]),
    }


def whitelisted(uuid: str, name: str) -> bool:
    """El UUID tiene que estar en la whitelist del SMP (con o sin guiones)."""
    try:
        entries = json.loads(WHITELIST.read_text())
    except Exception:
        # Sin whitelist legible no se abre la puerta: se cierra.
        return False
    plain = uuid.replace("-", "").lower()
    for e in entries:
        if str(e.get("uuid", "")).replace("-", "").lower() == plain:
            return True
    return False


def container_ip(uuid: str) -> str:
    out = subprocess.run(
        ["docker", "inspect", "-f",
         "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", uuid],
        capture_output=True, text=True, timeout=10,
    )
    ip = out.stdout.strip()
    if not ip:
        raise RuntimeError("no IP for the bot container")
    return ip


async def verified_player(username: str, server_id: str, note: str = ""):
    """Quien esta subiendo. Devuelve (profile, error_response).

    Dos caminos, y el primero es el bueno:

    1. Una NOTA FIRMADA por el servidor de Minecraft donde el jugador esta
       jugando (ver hub/vouch.py). El servidor ya lo autentico al dejarlo
       entrar, asi que no hace falta preguntarle a Mojang ni mirar la
       whitelist: estar conectado ES estar en la whitelist, y lo comprobo
       alguien que no puede equivocarse en eso.
    2. El baile de Mojang de siempre, para los servidores que no tienen el
       companion instalado. Sigue entero: nadie se queda sin subir por esto.

    ⚠️ Una nota que no cuadra NO cae al camino 2. Caer seria convertir una
    firma invalida en "probemos por la otra puerta", que es exactamente la
    senal que no hay que perder.
    """
    if note:
        profile, why = verify_note(note, config.UPLOAD_SECRET)
        if profile is not None:
            return profile, None
        print("[upload] signed note rejected: {}".format(why), flush=True)
        return None, PlainTextResponse("your server could not identify you",
                                       status_code=401)
    if not username or len(username) > 16 or not server_id or len(server_id) > 64:
        return None, PlainTextResponse("datos invalidos", status_code=400)
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(
                SESSION_URL,
                params={"username": username, "serverId": server_id},
                headers={"User-Agent": UA},
            )
    except Exception:
        return None, PlainTextResponse("could not reach Mojang", status_code=503)
    if response.status_code != 200 or not response.content:
        return None, PlainTextResponse("could not verify your session", status_code=401)
    profile = response.json()
    uuid = profile.get("id", "")
    if not uuid:
        return None, PlainTextResponse("unexpected answer from Mojang", status_code=401)
    # The admin's answer to "Only whitelisted players" is the rule; with it off,
    # a player Mojang vouched for may upload (4-nov: it was checked anyway and
    # an empty whitelist refused everybody with 403).
    if config.REQUIRE_WHITELIST and not whitelisted(uuid, profile.get("name", username)):
        return None, PlainTextResponse("you are not on this server's whitelist", status_code=403)
    return profile, None


def own_bridge():
    """The hub's own Discord bot, when there is no old bot to ask.

    With `bot_host` empty the bot is part of this process (hub/bridge.py), so
    what used to be an HTTP call to another container found by `docker
    inspect` is a function call, and the player is found by their W4VE
    account link instead of an IGN typed into a profile.
    """
    if BOT_UUID:
        return None
    try:
        from . import bridge
    except ImportError:
        return None
    return bridge.CURRENT


async def channel_list(ign: str, uuid: str = ""):
    """Pide al bot la lista calculada para la cuenta de Discord vinculada al IGN."""
    bridge = own_bridge()
    if bridge is not None:
        subject = "minecraft:" + uuid.replace("-", "").lower() if uuid else ""
        try:
            return JSONResponse({"channels": await bridge.screenshot_channels(subject)})
        except Exception as e:
            return PlainTextResponse("could not get the channels: {}".format(e), status_code=502)
    try:
        ip = container_ip(BOT_UUID)
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(
                "http://{}:{}/channels/{}".format(ip, BOT_PORT, BOT_SECRET),
                params={"ign": ign},
            )
        if response.status_code != 200:
            return PlainTextResponse("the bot did not give the list ({})".format(
                response.status_code), status_code=502)
        payload = response.json()
        channels = payload.get("channels") if isinstance(payload, dict) else None
        if not isinstance(channels, list):
            raise ValueError("answer without channels")
        return JSONResponse({"channels": channels})
    except Exception as e:
        return PlainTextResponse("could not get the channels: {}".format(e),
                                 status_code=502)


async def member_list(ign: str):
    """Pide al bot los nombres que se pueden completar como menciones."""
    bridge = own_bridge()
    if bridge is not None:
        try:
            return JSONResponse({"members": await bridge.mentions()})
        except Exception as e:
            return PlainTextResponse("could not get the members: {}".format(e), status_code=502)
    try:
        ip = container_ip(BOT_UUID)
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(
                "http://{}:{}/members/{}".format(ip, BOT_PORT, BOT_SECRET),
                params={"ign": ign},
            )
        if response.status_code != 200:
            return PlainTextResponse("the bot did not give the members ({})".format(
                response.status_code), status_code=502)
        payload = response.json()
        members = payload.get("members") if isinstance(payload, dict) else None
        if not isinstance(members, list):
            raise ValueError("answer without members")
        return JSONResponse({"members": members})
    except Exception as e:
        return PlainTextResponse("could not get the members: {}".format(e),
                                 status_code=502)


async def edit_message(ign: str, original: str, replacement: str):
    """Pide al bot editar el webhook reciente que pertenece a este IGN."""
    try:
        ip = container_ip(BOT_UUID)
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                "http://{}:{}/edit/{}".format(ip, BOT_PORT, BOT_SECRET),
                json={"ign": ign, "original": original, "replacement": replacement},
            )
        if response.status_code not in (200, 204):
            detail = (response.text or "")[:120]
            return PlainTextResponse("the bot could not edit ({}) {}".format(
                response.status_code, detail), status_code=502)
        return PlainTextResponse("ok")
    except Exception as e:
        return PlainTextResponse("could not edit the message: {}".format(e),
                                 status_code=502)


def store(data: bytes):
    """Normaliza y guarda igual que el publicador del bot. Devuelve (nombre, w, h)."""
    blob, w, h, ext = normalize(data)
    name = hashlib.sha1(blob).hexdigest()[:16] + "." + ext
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    dest = MEDIA_DIR / name
    if not dest.exists():
        tmp = dest.with_suffix(dest.suffix + ".tmp")
        tmp.write_bytes(blob)
        os.replace(tmp, dest)
        # El bot corre como 994:993 y su purga tiene que poder borrarlo.
        try:
            os.chown(dest, 994, 993)
        except PermissionError:
            pass
    return name, w, h


# A video from Discord reaches the game as its first seconds, as a GIF named
# <hash>-v<seconds>.gif: the mod (5.0.4) draws "▶ 0:25" on it and a click opens
# the whole video, whose link goes right before the token. Older mods see a GIF.
VIDEO_SECONDS = 6
VIDEO_HOSTS = ("https://cdn.discordapp.com/", "https://media.discordapp.net/")
_DURATION = re.compile(r"Duration: (\d+):(\d\d):(\d\d)")


def video_named(name: str, seconds: int) -> str:
    """abc.gif -> abc-v25.gif, in the media folder."""
    base, _, ext = name.rpartition(".")
    new = "%s-v%d.%s" % (base, max(0, min(int(seconds), 99999)), ext)
    source, target = MEDIA_DIR / name, MEDIA_DIR / new
    if not target.exists():
        os.replace(source, target)
    else:
        source.unlink(missing_ok=True)
    return new


def video_gif(source: str, protocols: str = "https,tls,tcp"):
    """The first seconds of a video as a GIF, without downloading all of it.

    ffmpeg reads over HTTP with ranges, so a screen recording with its index at
    the end works too. Only https/tls/tcp: a playlist cannot make ffmpeg open
    local files or other protocols. Returns (gif bytes, seconds of the video)."""
    vf = ("fps=10,scale=480:480:force_original_aspect_ratio=decrease:flags=lanczos,"
          "split[s0][s1];[s0]palettegen=max_colors=128:stats_mode=diff[p];"
          "[s1][p]paletteuse=dither=sierra2_4a")
    proc = subprocess.run(
        [config.FFMPEG, "-hide_banner", "-nostdin", "-protocol_whitelist", protocols,
         "-t", str(VIDEO_SECONDS), "-i", source, "-an", "-lavfi", vf,
         "-frames:v", "60", "-f", "gif", "pipe:1"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        timeout=45, check=False)
    log = proc.stderr.decode("utf-8", "replace")
    if proc.returncode != 0 or not proc.stdout:
        raise ValueError("ffmpeg could not read the video: " + log[-300:])
    found = _DURATION.search(log)
    seconds = int(found.group(1)) * 3600 + int(found.group(2)) * 60 + int(found.group(3)) if found else 0
    return proc.stdout, seconds


def store_video(url: str):
    """A Discord video as a preview in the media folder: (name, w, h) or None.
    Without ffmpeg (or when it fails), Discord's own still frame, as -v0."""
    if not url.startswith(VIDEO_HOSTS):
        return None
    try:
        gif, seconds = video_gif(url)
        name, w, h = store(gif)
        return video_named(name, seconds), w, h
    except Exception as error:      # noqa: BLE001 - the still frame is the fallback
        print("[upload] video preview failed, using a still frame: %s" % error)
    try:
        still = httpx.get(url + ("&" if "?" in url else "?") + "format=webp&width=480&height=480",
                          timeout=20, follow_redirects=False)
        if still.status_code != 200 or len(still.content) > 4 * 1024 * 1024:
            return None
        name, w, h = store(still.content)
        return video_named(name, 0), w, h
    except Exception as error:      # noqa: BLE001 - the [video] label still reads
        print("[upload] no still frame either: %s" % error)
        return None


def normalize(data: bytes, max_dim: int = IMG_MAX_DIM):
    """La imagen lista para mostrar, sin guardarla. Devuelve (bytes, w, h, ext).

    Mismos criterios que el lado de Discord: si ya viene bien no se toca (recomprimir
    una captura solo la empeora), y los GIF largos reparten cuadros en vez de
    cortarse, para que el bucle dure lo mismo.
    """
    from PIL import Image, ImageSequence

    img = Image.open(io.BytesIO(data))
    fmt = (img.format or "").upper()
    # Solo estos formatos animan de verdad. Un .jpg de camara o de movil suele ser
    # MPO (la foto grande mas copias chicas dentro del mismo archivo): Pillow lo
    # abre con is_animated=True y n_frames>1, y si le creemos sale un GIF con la
    # foto repetida en la esquina. El frame 0 de un MPO es la foto buena.
    animated = (fmt in ANIMATED_FORMATS
                and bool(getattr(img, "is_animated", False)) and img.n_frames > 1)
    # Que llego de verdad, para no adivinar cuando algo sale en el formato raro.
    print("[upload] recibido {} {} cuadros={} bytes={} -> animado={}".format(
        fmt, img.size, getattr(img, "n_frames", 1), len(data), animated), flush=True)

    if animated:
        if (max(img.size) <= GIF_MAX_DIM and img.n_frames <= GIF_MAX_FRAMES
                and len(data) <= 2 * 1024 * 1024 and fmt == "GIF"):
            blob, w, h, ext = data, img.size[0], img.size[1], "gif"
        else:
            all_durations = [max(20, int(f.info.get("duration", 100)))
                             for f in ImageSequence.Iterator(img)]
            total = len(all_durations)
            keep = min(total, GIF_MAX_FRAMES)
            picks = [(i * total) // keep for i in range(keep)]
            wanted = {p: i for i, p in enumerate(picks)}
            frames, durations = [], []
            for i, frame in enumerate(ImageSequence.Iterator(img)):
                if i not in wanted:
                    continue
                f = frame.convert("RGBA")
                f.thumbnail((GIF_MAX_DIM, GIF_MAX_DIM), Image.LANCZOS)
                frames.append(f)
                nxt = picks[wanted[i] + 1] if wanted[i] + 1 < keep else total
                durations.append(sum(all_durations[i:nxt]) or 20)
            if not frames:
                raise ValueError("GIF without frames")
            out = io.BytesIO()
            frames[0].save(out, format="GIF", save_all=True, append_images=frames[1:],
                           duration=durations, loop=0, disposal=2, optimize=True)
            blob, ext = out.getvalue(), "gif"
            w, h = frames[0].size
    else:
        needs_resize = max(img.size) > max_dim
        if not needs_resize and fmt in ("PNG", "JPEG") and len(data) <= 1536 * 1024:
            blob, ext = data, ("png" if fmt == "PNG" else "jpg")
            w, h = img.size
        else:
            im = img.convert("RGBA")
            if needs_resize:
                im.thumbnail((max_dim, max_dim), Image.LANCZOS)
            w, h = im.size
            has_alpha = im.getchannel("A").getextrema()[0] < 255
            png_buf = io.BytesIO()
            im.save(png_buf, format="PNG", optimize=True)
            png = png_buf.getvalue()
            if has_alpha:
                blob, ext = png, "png"
            else:
                jpg_buf = io.BytesIO()
                im.convert("RGB").save(jpg_buf, format="JPEG",
                                       quality=JPEG_QUALITY, optimize=True)
                jpg = jpg_buf.getvalue()
                blob, ext = (jpg, "jpg") if len(jpg) * 2 < len(png) else (png, "png")
    return blob, w, h, ext


@app.post("/upload")
async def upload(username: str = Form(""), serverId: str = Form(""),
                 caption: str = Form(""), discordChannel: str = Form(""),
                 action: str = Form(""), original: str = Form(""),
                 replacement: str = Form(""), token: str = Form(""),
                 recipientUuid: str = Form(""), recipientName: str = Form(""),
                 body: str = Form(""), after: int = Form(0),
                 serverName: str = Form(""), serverAddress: str = Form(""),
                 otherUuid: str = Form(""), otherName: str = Form(""),
                 vouch: str = Form(""),
                 before: int = Form(0), photoId: int = Form(0),
                 file: UploadFile = None):
    # Sync/send usan el token efimero obtenido en dm_login. No hacen un joinServer
    # cada cuatro segundos y tampoco exponen UUIDs sin autenticar.
    if action in ("dm_sync", "dm_send", "friend_request",
                  "friend_accept", "friend_remove"):
        identity = dm_session(token)
        if identity is None:
            return PlainTextResponse("sesion de DM expirada", status_code=401)
        dm_uuid, dm_name = identity
        if action == "dm_sync":
            try:
                from . import presence
                if presence.CURRENT is not None:
                    # Paired servers say where everybody is; what the client
                    # claims about it is not used (it is still online: it is
                    # syncing). Without them, as before.
                    found = presence.CURRENT.where(dm_uuid)
                    serverName, serverAddress = (found[1], "") if found else ("", "")
                DM_STORE.touch_presence(dm_uuid, dm_name, serverName, serverAddress)
                rows = DM_STORE.sync(dm_uuid, after)
                cursor = max([after] + [int(row["id"]) for row in rows])
                return JSONResponse({"messages": [dm_message_payload(row) for row in rows],
                                     "cursor": cursor,
                                     "social": DM_STORE.social(dm_uuid)})
            except Exception as e:
                return PlainTextResponse("could not sync DMs: {}".format(e),
                                         status_code=500)
        if action == "friend_request":
            if not friend_rate_ok(dm_uuid):
                return PlainTextResponse("too many friend requests",
                                         status_code=429)
            try:
                state = DM_STORE.friend_request(dm_uuid, otherUuid, otherName)
                return JSONResponse({"status": state, "social": DM_STORE.social(dm_uuid)})
            except ValueError as e:
                return PlainTextResponse(str(e), status_code=400)
            except Exception as e:
                return PlainTextResponse("could not send the request: {}".format(e),
                                         status_code=500)
        if action == "friend_accept":
            try:
                DM_STORE.friend_accept(dm_uuid, otherUuid)
                return JSONResponse({"status": "accepted",
                                     "social": DM_STORE.social(dm_uuid)})
            except ValueError as e:
                return PlainTextResponse(str(e), status_code=400)
            except Exception as e:
                return PlainTextResponse("could not accept the request: {}".format(e),
                                         status_code=500)
        if action == "friend_remove":
            try:
                DM_STORE.friend_remove(dm_uuid, otherUuid)
                return JSONResponse({"status": "removed",
                                     "social": DM_STORE.social(dm_uuid)})
            except ValueError as e:
                return PlainTextResponse(str(e), status_code=400)
            except Exception as e:
                return PlainTextResponse("could not remove the friend: {}".format(e),
                                         status_code=500)
        if not dm_rate_ok(dm_uuid):
            return PlainTextResponse("too many private messages", status_code=429)
        try:
            row = DM_STORE.send(dm_uuid, dm_name, recipientUuid, recipientName, body)
            return JSONResponse({"message": dm_message_payload(row)})
        except ValueError as e:
            return PlainTextResponse(str(e), status_code=400)
        except Exception as e:
            return PlainTextResponse("could not save the DM: {}".format(e), status_code=500)

    profile, auth_error = await verified_player(username, serverId, vouch)
    if auth_error is not None:
        return auth_error
    name = profile.get("name", username)
    uuid = profile.get("id", "")

    if action == "dm_login":
        try:
            plain_uuid = clean_uuid(uuid)
            DM_STORE.touch_profile(plain_uuid, name)
            now = time.time()
            for old_token, session in list(_dm_sessions.items()):
                if session[2] < now:
                    _dm_sessions.pop(old_token, None)
            session_token = secrets.token_urlsafe(32)
            _dm_sessions[session_token] = (plain_uuid, name, now + DM_SESSION_TTL)
            return JSONResponse({"token": session_token, "uuid": plain_uuid, "name": name})
        except Exception as e:
            return PlainTextResponse("could not start DMs: {}".format(e), status_code=500)

    # El mismo endpoint sirve para listar: nginx usa una location exacta y asi
    # no hace falta abrir otra ruta publica. No se aceptan listas anonimas: los
    # roles se calculan para el Discord vinculado al IGN ya verificado.
    if action == "channels":
        return await channel_list(name, uuid)

    if action == "members":
        return await member_list(name)

    if action not in ACTIONS:
        return PlainTextResponse("this server does not know how to do that", status_code=404)

    if action.startswith("album_") and not config.UPLOAD_ENABLED:
        return PlainTextResponse("this server has no album", status_code=404)

    if action == "album_list":
        photos, more = await run_in_threadpool(ALBUM.page, uuid, before, operators())
        return JSONResponse({"base": album_url(), "photos": photos, "more": more})

    if action == "album_delete":
        outcome = await run_in_threadpool(ALBUM.delete, photoId, uuid, operators())
        if outcome == "forbidden":
            return PlainTextResponse("only whoever added it can delete it", status_code=403)
        return JSONResponse({"status": outcome})

    if action == "edit":
        old = " ".join((original or "").split())[:256]
        after = " ".join((replacement or "").split())[:256]
        if not old or not after or old == after:
            return PlainTextResponse("edicion invalida", status_code=400)
        if not rate_ok(uuid):
            return PlainTextResponse("muchas ediciones seguidas", status_code=429)
        return await edit_message(name, old, after)

    if file is None:
        return PlainTextResponse("the file is missing", status_code=400)
    data = await file.read(MAX_BYTES + 1)
    if not data:
        return PlainTextResponse("empty file", status_code=400)
    if len(data) > MAX_BYTES:
        return PlainTextResponse("more than 8 MB", status_code=413)
    # El texto que acompana a la imagen. Se recorta y se le quitan los saltos de
    # linea: en el chat de MC una linea es una linea, y un salto partiria el
    # mensaje en dos dejando la imagen huerfana.
    caption = " ".join((caption or "").split())[:CAPTION_MAX]
    if action == "album_add":
        if not album_rate_ok(uuid):
            return PlainTextResponse("too many pictures for the album, try later", status_code=429)
        try:
            blob, w, h, ext = await run_in_threadpool(normalize, data, ALBUM_MAX_DIM)
            fname = hashlib.sha256(blob).hexdigest()[:32] + "." + ext
            row, new = await run_in_threadpool(ALBUM.add, fname, blob, w, h, uuid, name, caption)
        except Exception as e:
            return PlainTextResponse("could not process the image: {}".format(e), status_code=400)
        return JSONResponse({"base": album_url(), "new": new,
                             "photo": AlbumStore.payload(row, AlbumStore._plain(uuid))})
    discord_channel = (discordChannel or "").strip()
    if discord_channel and (not discord_channel.isdigit() or len(discord_channel) > 20):
        return PlainTextResponse("invalid Discord channel", status_code=400)

    # 1. Sin pasarse.
    if not rate_ok(uuid):
        return PlainTextResponse("too many images in a row, wait a bit", status_code=429)

    # 1b. Un doble envio no se reparte otra vez: al cliente le decimos que si,
    # porque la imagen ya salio.
    content = hashlib.sha256(data).hexdigest()
    if duplicate_upload(uuid, content, discord_channel):
        return PlainTextResponse("ok")

    # 2. A otro canal que no es el del chat: la imagen es para esa gente y
    # nadie mas, asi que va a Discord como archivo adjunto y el hub no se
    # queda con ella (una URL de /v1/media/ la veria cualquiera que la tenga).
    bridge = own_bridge()
    if bridge is not None and discord_channel and bridge.private_destination(discord_channel):
        try:
            blob, w, h, ext = normalize(data)
        except Exception as e:
            forget_upload(uuid, content, discord_channel)
            return PlainTextResponse("could not process the image: {}".format(e), status_code=400)
        try:
            await bridge.publish_attachment(name, "minecraft:" + uuid.replace("-", "").lower(),
                                            blob, ext, caption, discord_channel)
        except PermissionError:
            forget_upload(uuid, content, discord_channel)
            return PlainTextResponse("that channel is not allowed for you", status_code=403)
        except Exception as e:
            forget_upload(uuid, content, discord_channel)
            return PlainTextResponse("could not publish it: {}".format(e), status_code=502)
        return PlainTextResponse("ok")

    # 3. Normalizar y guardar.
    try:
        fname, w, h = store(data)
    except Exception as e:
        forget_upload(uuid, content, discord_channel)
        return PlainTextResponse("could not process the image: {}".format(e), status_code=400)

    # 4. Avisarle al bot para que la reparta, SI hay bot.
    #
    # Sin bot no hay nada que avisar y no ha pasado nada malo: la imagen esta
    # guardada y el cliente ya tiene su URL, que es todo lo que necesitaba.
    # Antes se avisaba siempre, asi que una instalacion sin Discord contestaba
    # 502 a cada subida con la imagen ya en disco: el jugador veia un error y
    # la imagen estaba. Discord es un invitado de esto, no su centro.
    if bridge is not None:
        try:
            await bridge.publish_upload(name, "minecraft:" + uuid.replace("-", "").lower(),
                                        fname, w, h, caption, discord_channel)
        except PermissionError:
            forget_upload(uuid, content, discord_channel)
            return PlainTextResponse("that channel is not allowed for you", status_code=403)
        except Exception as e:
            forget_upload(uuid, content, discord_channel)
            return PlainTextResponse("could not publish it: {}".format(e), status_code=502)
        return PlainTextResponse("ok")
    if not BOT_UUID:
        return PlainTextResponse("ok")
    try:
        ip = container_ip(BOT_UUID)
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(
                "http://{}:{}/upload/{}".format(ip, BOT_PORT, BOT_SECRET),
                json={"ign": name, "file": fname, "width": w, "height": h,
                      "caption": caption, "discord_channel": discord_channel})
        if r.status_code not in (200, 204):
            forget_upload(uuid, content, discord_channel)
            return PlainTextResponse("the bot did not accept it ({})".format(r.status_code),
                                     status_code=502)
    except Exception as e:
        forget_upload(uuid, content, discord_channel)
        return PlainTextResponse("could not tell the bot: {}".format(e), status_code=502)

    return PlainTextResponse("ok")
@app.get("/upload/health")
async def health():
    return PlainTextResponse("ok")
