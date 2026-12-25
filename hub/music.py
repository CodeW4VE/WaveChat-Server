"""WaveChat music backend: convierte un enlace en una pista que el juego puede sonar.

Otra ruta del mismo proceso. Viene apagada por defecto: es la parte mas cara
de mantener viva de todo WaveChat.
nginx (api.w4ve.xyz/v1/music/...) hace proxy aqui y sirve los .ogg como estaticos.

Quien pide una cancion se verifica igual que quien sube una imagen: el mod se une
a los servidores de sesion de Mojang con un `serverId` al azar y aqui le
preguntamos a Mojang quien se unio con ese id, ademas de exigir estar en la
whitelist del SMP. **Esto no es opcional**: sin ello cualquiera podria hacer que
nuestro servidor se descargue lo que le de la gana.

Lo que sale de aqui es OGG Vorbis, que es lo unico que Minecraft sabe decodificar,
y una portada cuadrada en PNG. La misma cancion pedida dos veces no se vuelve a
bajar: el identificador es el del video, asi que el segundo en pedirla la tiene al
instante.
"""
import asyncio
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
from pathlib import Path

import httpx
from fastapi import APIRouter, Form, Request, UploadFile
from fastapi.responses import JSONResponse, PlainTextResponse

from . import config

BASE = Path(__file__).resolve().parent

MUSIC_DIR = config.MUSIC_DIR
WHITELIST = config.WHITELIST
YTDLP = config.YTDLP
# Opcional: sesion de YouTube. Sin ella, YouTube rechaza a las IP de datacenter.
COOKIES = config.COOKIES
FFMPEG = config.FFMPEG

SESSION_URL = config.SESSION_URL
UA = config.USER_AGENT

# Un tema de mas de esto no es una cancion, es un directo o un recopilatorio de
# diez horas: no cabe en el disco ni tiene sentido en una jam.
MAX_SECONDS = 12 * 60
# Tope del disco que puede ocupar la cache. El Hetzner va justo, asi que cuando se
# pasa se borra lo que lleva mas tiempo sin sonar.
CACHE_BYTES = config.MUSIC_QUOTA
# Calidad de la conversion a Vorbis, que es la unica que decidimos nosotros.
#
# **Medido, no elegido a ojo**: lo mejor que da YouTube son ~134 kbps en Opus, y
# con q4 saliamos a 119 kbps. Es decir, coger algo ya comprimido y volver a
# comprimirlo MAS: la perdida de generacion, que es donde de verdad se estropea
# el sonido. q6 sale a 171 kbps, con margen de sobra sobre la fuente, y asi el
# limite vuelve a ser YouTube y no nosotros.
#
# Cuesta un 44% mas de disco por cancion (5,9 MB frente a 4,1 en un tema de
# 4:50), que con el tope de cache que ya hay es un precio razonable por que se
# oiga como debe.
AUDIO_QUALITY = config.AUDIO_QUALITY
RATE_PER_MINUTE = 4
RATE_PER_DAY = 80

# A router and not an application: this half is mounted into the one
# process of `hub.main`, which is what makes WaveChat one thing to
# install rather than two units somebody has to remember.
app = APIRouter()


def NO_CACHE():
    """What the song-keeping endpoints answer on a hub that only runs jams."""
    return PlainTextResponse("this server does not keep songs: each player fetches their own",
                             status_code=404)

# ---------------------------------------------------------------- estadisticas
#
# La mina son los latidos: cada quince segundos alguien dice "sigo en esta", asi
# que apuntarlos ES el historial de escucha, sin pedirle nada a nadie ni tocar el
# cliente. Lo unico que hay que cuidar es no fiarse del reloj de nadie: lo que se
# suma es el hueco REAL entre dos latidos de esa persona, con un tope, para que
# un cliente que estuvo dormido tres horas no aparezca escuchando tres horas.
DB = config.MUSIC_DB
# Mas que esto entre dos latidos no es musica sonando, es un cliente que volvio.
MAX_GAP = 40.0
_db_lock = threading.Lock()
_last_beat: dict[str, float] = {}
_last_track: dict[str, str] = {}

_db = sqlite3.connect(DB, check_same_thread=False)
_db.executescript("""
CREATE TABLE IF NOT EXISTS listens (
    player  TEXT NOT NULL,
    track   TEXT NOT NULL,
    seconds REAL NOT NULL,
    at      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS listens_at ON listens(at);
CREATE INDEX IF NOT EXISTS listens_player ON listens(player);
CREATE TABLE IF NOT EXISTS songs (
    id       TEXT PRIMARY KEY,
    title    TEXT,
    artist   TEXT,
    added_by TEXT,
    added_at INTEGER,
    plays    INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS together (
    a       TEXT NOT NULL,
    b       TEXT NOT NULL,
    seconds REAL NOT NULL,
    PRIMARY KEY (a, b)
);
-- Un grupo es una jam a la que alguien le puso nombre, y por eso deja de vivir
-- en memoria: el nombre es lo que dice "esto queremos que siga existiendo". El
-- grupo con Hugo y Pyra sigue ahi mañana, con lo que se hablo dentro, y se
-- revive volviendo a entrar. Lo efimero (quien esta escuchando AHORA) se queda
-- en memoria, que es lo unico que de verdad caduca.
CREATE TABLE IF NOT EXISTS groups (
    key      TEXT PRIMARY KEY,
    name     TEXT NOT NULL,
    created  INTEGER NOT NULL,
    active   INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS group_members (
    key    TEXT NOT NULL,
    player TEXT NOT NULL,
    joined INTEGER NOT NULL,
    seen   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (key, player)
);
CREATE TABLE IF NOT EXISTS group_chat (
    key  TEXT NOT NULL,
    who  TEXT NOT NULL,
    text TEXT NOT NULL,
    at   INTEGER NOT NULL
);
-- Solo por `key`: SQLite no deja indexar el rowid (ya ES el orden de
-- la tabla), y es justo por eso que sirve de cursor.
CREATE INDEX IF NOT EXISTS group_chat_key ON group_chat(key);
""")
_db.commit()


def chat_count(key: str) -> int:
    with _db_lock:
        return _db.execute("SELECT COUNT(*) FROM group_chat WHERE key = ?",
                           (key,)).fetchone()[0]


def group_row(key: str):
    with _db_lock:
        return _db.execute("SELECT key, name, created FROM groups WHERE key = ?",
                           (key,)).fetchone()


def save_group(jam: dict, now: float) -> None:
    """Guarda el grupo y a quien esta dentro. Ponerle nombre es esto."""
    with _db_lock:
        _db.execute("INSERT INTO groups (key, name, created, active) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET name = excluded.name, "
                    "active = excluded.active",
                    (jam["key"], jam["name"], int(now), int(now)))
        for who in jam["people"]:
            _db.execute("INSERT OR IGNORE INTO group_members (key, player, joined) "
                        "VALUES (?, ?, ?)", (jam["key"], who, int(now)))
        _db.commit()


def join_group(key: str, who: str, now: float) -> None:
    """Entrar a un grupo es quedarse en el: mañana sigue siendo tuyo."""
    with _db_lock:
        _db.execute("UPDATE groups SET active = ? WHERE key = ?", (int(now), key))
        _db.execute("INSERT OR IGNORE INTO group_members (key, player, joined) "
                    "VALUES (?, ?, ?)", (key, who, int(now)))
        _db.commit()


def save_line(key: str, who: str, text: str, now: float) -> int:
    with _db_lock:
        cursor = _db.execute(
            "INSERT INTO group_chat (key, who, text, at) VALUES (?, ?, ?, ?)",
            (key, who, text, int(now * 1000)))
        _db.execute("UPDATE groups SET active = ? WHERE key = ?", (int(now), key))
        # Se recorta por grupo, no en global: un grupo muy hablador no puede
        # borrarle la conversacion a otro.
        _db.execute(
            "DELETE FROM group_chat WHERE key = ? AND rowid NOT IN "
            "(SELECT rowid FROM group_chat WHERE key = ? ORDER BY rowid DESC LIMIT ?)",
            (key, key, GROUP_CHAT_MAX))
        _db.commit()
        return cursor.lastrowid


def read_lines(key: str, since: int) -> tuple:
    """Lo dicho en un grupo despues del punto en que se quedo quien pregunta.

    El cursor es el **rowid**, no cuantos mensajes llevas: un contador se
    descuadra en cuanto se recorta lo viejo, y una hora no sirve porque los
    relojes de dos maquinas no coinciden. El rowid solo crece.
    """
    with _db_lock:
        rows = _db.execute(
            "SELECT rowid, who, text, at FROM group_chat WHERE key = ? AND rowid > ? "
            "ORDER BY rowid LIMIT ?", (key, since, GROUP_CHAT_MAX)).fetchall()
    messages = [{"who": r[1], "text": r[2], "at": r[3]} for r in rows]
    return messages, (rows[-1][0] if rows else since)


def record_listen(name: str, track_id: str, title: str, artist: str,
                  others: list, now: float) -> None:
    """Apunta el rato escuchado desde el latido anterior de esta persona.

    Ademas suma el rato compartido con cada quien este en la misma jam, que es
    de donde sale el "con quien escuchas mas". Se suma la MITAD por cada lado:
    los dos laten, y entre los dos completan el rato una sola vez.
    """
    previous = _last_beat.get(name)
    _last_beat[name] = now
    gap = 0.0 if previous is None else min(now - previous, MAX_GAP)
    with _db_lock:
        started = False
        row = _db.execute("SELECT title, artist FROM songs WHERE id = ?",
                          (track_id,)).fetchone()
        if row is None:
            _db.execute("INSERT INTO songs (id, title, artist, added_at, plays) "
                        "VALUES (?, ?, ?, ?, 0)",
                        (track_id, title[:120] or track_id, artist[:80], int(now)))
        elif title and not row[0]:
            _db.execute("UPDATE songs SET title = ?, artist = ? WHERE id = ?",
                        (title[:120], artist[:80], track_id))
        # Un "play" es empezar una cancion, no seguir en ella: se cuenta cuando
        # esta persona no venia ya de esta misma pista.
        last_track = _last_track.get(name)
        if last_track != track_id:
            _last_track[name] = track_id
            started = True
            _db.execute("UPDATE songs SET plays = plays + 1 WHERE id = ?", (track_id,))
        if gap > 0:
            _db.execute("INSERT INTO listens (player, track, seconds, at) VALUES (?, ?, ?, ?)",
                        (name, track_id, gap, int(now)))
            for other in others:
                a, b = sorted((name, other))
                _db.execute(
                    "INSERT INTO together (a, b, seconds) VALUES (?, ?, ?) "
                    "ON CONFLICT(a, b) DO UPDATE SET seconds = seconds + ?",
                    (a, b, gap / 2, gap / 2))
        _db.commit()
    return started


_recent: dict[str, list[float]] = {}
# Un mismo video pedido a la vez por dos personas se baja UNA sola vez: la segunda
# espera a la primera en lugar de lanzar otro yt-dlp.
_in_flight: dict[str, asyncio.Task] = {}

ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def whitelisted(uuid: str) -> bool:
    """El UUID tiene que estar en la whitelist del SMP (con o sin guiones)."""
    try:
        entries = json.loads(WHITELIST.read_text())
    except Exception:
        # Sin whitelist legible no se abre la puerta: se cierra.
        return False
    plain = uuid.replace("-", "").lower()
    return any(str(e.get("uuid", "")).replace("-", "").lower() == plain for e in entries)


async def verified_player(username: str, server_id: str):
    """Verifica sesion premium y whitelist. Devuelve (profile, error_response)."""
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
    if not whitelisted(uuid):
        return None, PlainTextResponse("you are not on this server's whitelist", status_code=403)
    return profile, None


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


def as_query(text: str) -> str:
    """Un enlace se usa tal cual; cualquier otra cosa se busca.

    Es lo que hace que se pueda escribir el nombre de la cancion en vez de ir a
    buscar la URL, que es como se usa un bot de musica y como lo pidio el usuario.
    """
    text = text.strip()
    if text.startswith(("http://", "https://")):
        return text
    return "ytsearch1:" + text


def ytdlp_args() -> list:
    """Argumentos comunes. Las cookies solo se pasan si el archivo existe.

    YouTube rechaza a las IP de datacenter con "confirma que no eres un bot", asi
    que desde el Hetzner no se puede sacar nada sin una sesion. El archivo es
    opcional a proposito: sin el, el servicio sigue en pie y contesta un error
    claro en vez de no arrancar.
    """
    args = [YTDLP, "--no-playlist"]
    if COOKIES and COOKIES.is_file():
        args += ["--cookies", str(COOKIES)]
    return args


def probe(text: str) -> dict:
    """Metadatos sin bajar nada. Sirve para rechazar antes de gastar disco."""
    out = subprocess.run(
        ytdlp_args() + ["--skip-download", "--dump-single-json", as_query(text)],
        capture_output=True, text=True, timeout=120, check=False,
    )
    if out.returncode != 0:
        raise ValueError(friendly(out.stderr or "yt-dlp fallo"))
    info = json.loads(out.stdout)
    # Una busqueda devuelve una lista de resultados; nos quedamos con el primero.
    if info.get("_type") == "playlist" and info.get("entries"):
        info = info["entries"][0]
    return info


def friendly(stderr: str) -> str:
    """El error de yt-dlp, en algo que se pueda leer dentro del juego."""
    text = stderr.strip()
    if "not a bot" in text or "Sign in to confirm" in text:
        return ("YouTube is asking the server to sign in; "
                "tell an admin (the cookies are missing)")
    if "Video unavailable" in text or "Private video" in text:
        return "that video is not available"
    if "No video results" in text or "no results" in text.lower():
        return "could not find anything with that name"
    return text[-200:]


def fetch(url: str, track_id: str) -> None:
    """Baja el audio a OGG Vorbis y la portada a PNG, en su sitio definitivo."""
    MUSIC_DIR.mkdir(parents=True, exist_ok=True)
    tmp = MUSIC_DIR / ("tmp-" + track_id)
    subprocess.run(
        ytdlp_args() + ["-x", "--audio-format", "vorbis",
         "--audio-quality", AUDIO_QUALITY,
         "--write-thumbnail", "--convert-thumbnails", "png",
         "-o", str(tmp) + ".%(ext)s", as_query(url)],
        capture_output=True, text=True, timeout=600, check=True,
    )
    produced = tmp.with_suffix(".ogg")
    if not produced.is_file():
        raise ValueError("yt-dlp did not leave an .ogg")
    produced.replace(MUSIC_DIR / (track_id + ".ogg"))
    art = tmp.with_suffix(".png")
    if art.is_file():
        art.replace(MUSIC_DIR / (track_id + ".png"))
    # Cualquier resto (miniaturas en otro formato, partes a medias).
    for leftover in MUSIC_DIR.glob("tmp-" + track_id + "*"):
        leftover.unlink(missing_ok=True)


def convert(track_id: str, audio: bytes, picture: bytes) -> None:
    """Pasa a OGG Vorbis lo que haya mandado el cliente.

    **Convierte el servidor y no el cliente a proposito.** El cliente necesita
    yt-dlp (30 MB) porque YouTube no le habla al servidor, pero ffmpeg para
    Windows son 73-162 MB mas, y pedirle eso a cada persona del server es tanto
    como no tener la funcion. Aqui ffmpeg ya esta.
    """
    # Si ya llega como OGG Vorbis, se guarda tal cual. Volver a codificar algo
    # que ya esta codificado es perdida de generacion por nada, y esto pasa
    # cuando alguien comparte una cancion que ya tenia convertida en su disco.
    if audio[:4] == b"OggS" and b"vorbis" in audio[:4096]:
        (MUSIC_DIR / (track_id + ".ogg")).write_bytes(audio)
        if picture:
            art_source = MUSIC_DIR / ("up-" + track_id + ".img")
            art_source.write_bytes(picture)
            try:
                subprocess.run(
                    [FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
                     "-i", str(art_source), str(MUSIC_DIR / (track_id + ".png"))],
                    capture_output=True, timeout=60, check=False)
            finally:
                art_source.unlink(missing_ok=True)
        return

    source = MUSIC_DIR / ("up-" + track_id + ".src")
    target = MUSIC_DIR / ("up-" + track_id + ".ogg")
    source.write_bytes(audio)
    try:
        out = subprocess.run(
            [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-i", str(source),
             "-vn", "-c:a", "libvorbis", "-q:a", AUDIO_QUALITY, str(target)],
            capture_output=True, text=True, timeout=300, check=False)
        if out.returncode != 0 or not target.is_file():
            raise ValueError((out.stderr or "ffmpeg fallo")[-200:])
        target.replace(MUSIC_DIR / (track_id + ".ogg"))
    finally:
        source.unlink(missing_ok=True)
        target.unlink(missing_ok=True)

    if picture:
        art_source = MUSIC_DIR / ("up-" + track_id + ".img")
        art_target = MUSIC_DIR / ("up-" + track_id + ".png")
        art_source.write_bytes(picture)
        try:
            subprocess.run(
                [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-i", str(art_source),
                 str(art_target)],
                capture_output=True, timeout=60, check=False)
            if art_target.is_file():
                art_target.replace(MUSIC_DIR / (track_id + ".png"))
        finally:
            art_source.unlink(missing_ok=True)
            art_target.unlink(missing_ok=True)


def measure(path) -> float:
    """Cuanto dura un archivo, preguntandoselo a ffmpeg. 0 si no se puede."""
    try:
        out = subprocess.run(
            # Solo el nombre del final: una ruta como /opt/ffmpeg/bin/ffmpeg no
            # puede convertirse en /opt/ffprobe/bin/ffprobe.
            [FFMPEG[::-1].replace("gepmff", "eborpff", 1)[::-1], "-v", "error",
             "-show_entries",
             "format=duration", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=30, check=False)
        return float(out.stdout.strip() or 0)
    except Exception:
        return 0.0


def purge() -> None:
    """Deja la cache por debajo del tope, tirando lo mas viejo por acceso."""
    try:
        files = [f for f in MUSIC_DIR.iterdir() if f.is_file()]
    except FileNotFoundError:
        return
    total = sum(f.stat().st_size for f in files)
    if total <= CACHE_BYTES:
        return
    # Por fecha de ACCESO, no de creacion: una cancion que suena cada dia se queda
    # aunque sea la mas antigua.
    for f in sorted(files, key=lambda p: p.stat().st_atime):
        if total <= CACHE_BYTES:
            break
        total -= f.stat().st_size
        f.unlink(missing_ok=True)


def describe(info: dict, track_id: str) -> dict:
    """Lo que el juego necesita para pintar el HUD."""
    art = MUSIC_DIR / (track_id + ".png")
    return {
        "id": track_id,
        "title": (info.get("track") or info.get("title") or "?")[:120],
        "artist": (info.get("artist") or info.get("uploader") or "")[:80],
        "seconds": float(info.get("duration") or 0),
        "art": track_id + ".png" if art.is_file() else "",
    }


async def resolve_now(url: str, track_id: str) -> dict:
    loop = asyncio.get_running_loop()
    info = await loop.run_in_executor(None, probe, url)
    seconds = float(info.get("duration") or 0)
    if seconds <= 0:
        raise ValueError("cannot tell how long it is (a live stream?)")
    if seconds > MAX_SECONDS:
        raise ValueError("it is {} min long; the limit is {}".format(
            int(seconds // 60), MAX_SECONDS // 60))
    if not (MUSIC_DIR / (track_id + ".ogg")).is_file():
        await loop.run_in_executor(None, fetch, url, track_id)
        await loop.run_in_executor(None, purge)
    return describe(info, track_id)


@app.post("/music/resolve")
async def music_resolve(username: str = Form(""), serverId: str = Form(""),
                        url: str = Form("")):
    if not config.MUSIC_CACHE:
        return NO_CACHE()
    profile, error = await verified_player(username, serverId)
    if error is not None:
        return error
    if not url or len(url) > 400:
        return PlainTextResponse("type a name or paste a link", status_code=400)
    if not rate_ok(profile["id"]):
        return PlainTextResponse("too fast, wait a moment", status_code=429)

    try:
        info = await asyncio.get_running_loop().run_in_executor(None, probe, url)
    except Exception as exc:
        return PlainTextResponse("could not read the link: {}".format(exc)[:300], status_code=400)

    track_id = str(info.get("id") or "")
    if not ID_RE.match(track_id):
        return PlainTextResponse("that link has no usable id", status_code=400)

    # Ya cacheada: se contesta sin tocar el disco ni la red.
    if (MUSIC_DIR / (track_id + ".ogg")).is_file():
        os.utime(MUSIC_DIR / (track_id + ".ogg"), None)
        return JSONResponse(describe(info, track_id))

    task = _in_flight.get(track_id)
    if task is None:
        task = asyncio.create_task(resolve_now(url, track_id))
        _in_flight[track_id] = task
        task.add_done_callback(lambda _t, k=track_id: _in_flight.pop(k, None))
    try:
        return JSONResponse(await task)
    except Exception as exc:
        return PlainTextResponse("could not prepare the song: {}".format(exc)[:300],
                                 status_code=502)


# Tope de lo que se acepta subido: una cancion de 12 min en Vorbis ~128 kbps se
# queda muy por debajo, y asi un archivo raro no llena el disco.
MAX_UPLOAD = 24 * 1024 * 1024
MAX_ART = 2 * 1024 * 1024


@app.post("/music/upload")
async def music_upload(username: str = Form(""), serverId: str = Form(""),
                       id: str = Form(""), title: str = Form(""),
                       artist: str = Form(""), seconds: float = Form(0.0),
                       track: UploadFile = None, art: UploadFile = None):
    if not config.MUSIC_CACHE:
        return NO_CACHE()
    """Recibe una pista que ya convirtio el cliente.

    Existe porque **YouTube rechaza a las IP de datacenter** y desde una conexion
    domestica no hace falta ni cuenta ni cookies: baja quien pone la cancion, y a
    partir de ahi el archivo vive aqui y lo demas la escuchan aunque esa persona
    se vaya. El servidor no habla con YouTube en ningun momento.
    """
    profile, error = await verified_player(username, serverId)
    if error is not None:
        return error
    if not ID_RE.match(id or ""):
        return PlainTextResponse("id invalido", status_code=400)
    # **No se rechaza por no saber cuanto dura.** El cliente no siempre lo sabe
    # (una cancion sacada de un album llega con su nombre y poco mas) y esto
    # tiraba TODAS las subidas con un 400, asi que nadie compartia nada y al
    # pulsar una invitacion salia "HTTP 404" sobre una cancion que existia en el
    # PC de quien la puso. Aqui hay ffmpeg: se mide despues de convertir, que es
    # el unico numero en el que se puede confiar de todas formas.
    if seconds > MAX_SECONDS:
        return PlainTextResponse("duracion fuera de rango", status_code=400)
    if not rate_ok(profile["id"]):
        return PlainTextResponse("too fast, wait a moment", status_code=429)

    destination = MUSIC_DIR / (id + ".ogg")
    if destination.is_file():
        # Ya la subio alguien: no se pisa, se responde que ya esta.
        os.utime(destination, None)
        return JSONResponse({"id": id, "stored": False})

    if track is None:
        return PlainTextResponse("the file is missing", status_code=400)
    data = await track.read(MAX_UPLOAD + 1)
    if len(data) > MAX_UPLOAD:
        return PlainTextResponse("the file is too big", status_code=413)
    if not data:
        return PlainTextResponse("the file came empty", status_code=400)

    MUSIC_DIR.mkdir(parents=True, exist_ok=True)
    picture = await art.read(MAX_ART + 1) if art is not None else b""
    if len(picture) > MAX_ART:
        picture = b""
    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(None, convert, id, data, picture)
    except Exception as exc:
        return PlainTextResponse("could not convert the audio: {}".format(exc)[:200],
                                 status_code=400)

    if seconds <= 0:
        seconds = measure(MUSIC_DIR / (id + ".ogg"))
        if seconds > MAX_SECONDS:
            (MUSIC_DIR / (id + ".ogg")).unlink(missing_ok=True)
            return PlainTextResponse("it is too long", status_code=400)

    meta = {"id": id, "title": (title or id)[:120], "artist": (artist or "")[:80],
            "seconds": float(seconds),
            "art": id + ".png" if (MUSIC_DIR / (id + ".png")).is_file() else ""}
    (MUSIC_DIR / (id + ".json")).write_text(json.dumps(meta, ensure_ascii=False))
    # Quien la trajo se apunta aqui y en ningun otro sitio: es el unico momento
    # en que se sabe, y es la mitad de "quien pone la musica en este server".
    with _db_lock:
        _db.execute(
            "INSERT INTO songs (id, title, artist, added_by, added_at, plays) "
            "VALUES (?, ?, ?, ?, ?, 0) ON CONFLICT(id) DO UPDATE SET "
            "title = excluded.title, artist = excluded.artist, "
            "added_by = COALESCE(NULLIF(songs.added_by, ''), excluded.added_by), "
            "added_at = COALESCE(songs.added_at, excluded.added_at)",
            (id, meta["title"], meta["artist"], profile.get("name", username),
             int(time.time())))
        _db.commit()
    purge()
    return JSONResponse({"id": id, "stored": True})


# Quien esta escuchando que, y hasta cuando. Solo en memoria: si el servicio se
# reinicia, cada cliente vuelve a anunciarse en su siguiente latido.
_tokens: dict[str, tuple[str, float]] = {}
LISTEN_TTL = 45          # sin latido en este tiempo, se deja de estar escuchando
TOKEN_TTL = 12 * 3600

# Las jams vivas. Una jam es una PISTA + un INSTANTE DE ARRANQUE, no una sala:
# quien tiene la aguja en el mismo sitio esta en la misma jam, y ya esta.
#
# Por que agrupar por instante y no solo por cancion: dos personas oyendo lo
# mismo cada una por su cuenta NO estan escuchando juntas, y era justo lo que se
# pidio poder distinguir ("unirse a A y B, o a C y D"). Y por que con margen: el
# instante lo calcula cada cliente desde su propia aguja, asi que dos que van
# juntos nunca dan el mismo numero exacto.
_jams: list[dict] = []
JAM_WINDOW_MS = 3000

# Una jam con NOMBRE deja de ser un accidente y pasa a ser un sitio: "metal",
# "para currar", lo que sea. Y ahi esta la diferencia que manda en todo el
# diseño: una jam anonima se agrupa sola por pista+instante y muere cuando
# cambia la cancion, pero una con nombre **tiene que sobrevivir al cambio de
# cancion**, o no seria un canal de metal, seria un canal de UNA cancion de
# metal. Por eso quien esta dentro lleva la llave de la sala en su latido, y es
# la llave la que manda, no lo que suene en ese momento.
JAM_NAME_MAX = 24
# Lo que se guarda de un grupo. Mas generoso que el de una jam suelta: un grupo
# es un sitio al que se vuelve, asi que su conversacion tiene que seguir ahi.
GROUP_CHAT_MAX = 1000
JAM_MESSAGE_MAX = 240


def track_seconds(track_id: str) -> float:
    """Lo que dura una pista, de lo que se guardo al compartirla. 0 si no consta."""
    try:
        meta = json.loads((MUSIC_DIR / (track_id + ".json")).read_text())
        return float(meta.get("seconds") or 0)
    except Exception:
        return 0.0


def quiet_if_finished(jam: dict, now: float) -> None:
    """Una cancion que ya termino deja de ser "lo que suena en la sala".

    Sin esto la sala seguia anunciandola, y el cliente de quien acababa de
    terminarla se reenganchaba a un punto **pasado el final**: la pista se
    acababa al instante y vuelta a empezar. Se oia como la misma cancion
    repitiendose sin parar.
    """
    if not jam.get("id") or not jam.get("epoch"):
        return
    length = track_seconds(jam["id"]) or float(jam.get("seconds") or 0)
    if length <= 0:
        return
    if now - jam["epoch"] / 1000.0 > length + 2:
        jam["prev_id"] = jam["id"]
        jam["id"] = ""
        jam["epoch"] = 0
        jam["title"] = ""
        jam["artist"] = ""


def quiet_if_nobody_listens(jam: dict) -> None:
    """Si nadie de la sala tiene nada puesto, la sala no esta sonando.

    Sin esto la sala se quedaba anunciando la ultima cancion para siempre, y el
    cliente de quien no estaba escuchando nada se reenganchaba a ella en cada
    latido: sonaba medio segundo, terminaba (porque ya habia terminado), y otra
    vez. Eso es el disco de la esquina parpadeando cada segundo.
    """
    if any(sitting.get("id") for sitting in jam["people"].values()):
        return
    jam["id"] = ""
    jam["epoch"] = 0
    jam["title"] = ""
    jam["artist"] = ""


def prune_jams(now: float) -> None:
    """Saca a quien lleva rato sin dar señales, y cierra las salas que sobran.

    Una jam anonima sin nadie no es nada y se va en cuanto se queda vacia. Una
    con nombre aguanta un rato: si se fuera igual de rapido, cambiar de cancion
    o irse a comer borraria el sitio, que es justo lo contrario de tener uno.
    """
    for jam in _jams:
        for who, sitting in list(jam["people"].items()):
            if sitting["until"] < now:
                jam["people"].pop(who, None)
        if jam["people"]:
            jam["empty_since"] = 0.0
        elif not jam.get("empty_since"):
            jam["empty_since"] = now
    # Una jam viva sin nadie ya no es nada. Si tenia nombre no se pierde: eso
    # esta guardado como grupo, y volver a entrar la levanta otra vez.
    _jams[:] = [jam for jam in _jams if jam["people"]]


def leave_jams(name: str) -> None:
    for jam in _jams:
        jam["people"].pop(name, None)


def set_track(jam: dict, track_id: str, epoch: int, title: str, artist: str,
              seconds: float = 0.0) -> None:
    jam["prev_id"] = jam.get("id", "")
    # Nadie pone una cancion para dejarla parada.
    jam["paused"] = False
    jam["paused_at"] = 0.0
    """Pone una cancion en la sala y avanza el turno.

    En una jam suena una cosa y la oyen todos: quien pone algo manda y los demas
    le siguen. Lo unico que hay que filtrar es al que **aun no se ha enterado**,
    que sigue latiendo con la cancion vieja unos segundos; si eso se tomara por
    una eleccion, las dos canciones se pisarian sin parar. Por eso se guarda
    `prev_id`: un latido que trae justo la cancion anterior es alguien
    retrasado, y cualquier otra cosa es alguien eligiendo.

    El turno (`seq`) se sigue mandando para que el cliente sepa si va al dia.
    """
    jam["id"] = track_id
    jam["epoch"] = epoch
    jam["title"] = title[:120] or track_id
    jam["artist"] = artist[:80]
    # How long it is, as the one who put it on measured it: without a cache there
    # is no file here to measure, and the room has to know when the song ends.
    jam["seconds"] = seconds if 0 < seconds < 6 * 3600 else 0.0
    jam["seq"] = jam.get("seq", 0) + 1


def did(jam: dict, who: str, what: str, now: float) -> None:
    """Who changed what the room hears, so the others can be told (WaveChat 5.0).

    `what` is track, seek, pause or resume. It travels with every beat until the
    next change; the client shows it once, keyed by `seq`, and never to `who`.
    """
    at = jam.get("paused_at", 0.0) if jam.get("paused") else \
        max(0.0, now - (jam.get("epoch") or 0) / 1000.0)
    jam["did"] = {"seq": jam.get("seq", 0), "who": who, "what": what,
                  "title": jam.get("title", ""), "at": round(at, 1)}


def jam_by_key(key: str) -> dict | None:
    for jam in _jams:
        if jam["key"] == key:
            return jam
    return None


def find_jam(track_id: str, epoch: int) -> dict | None:
    """La jam de esta pista cuya aguja va por donde la nuestra, si la hay.

    Solo mira las que NO tienen nombre. A una sala con nombre se entra porque se
    quiere, no porque el azar te haya puesto la misma cancion en el mismo
    segundo: si no, alguien escuchando lo mismo por su cuenta caeria dentro del
    canal de metal sin haber pedido entrar.
    """
    best = None
    best_gap = None
    for jam in _jams:
        if jam.get("name"):
            continue
        for sitting in jam["people"].values():
            if sitting["id"] != track_id:
                continue
            gap = abs(sitting["epoch"] - epoch)
            if gap <= JAM_WINDOW_MS and (best_gap is None or gap < best_gap):
                best, best_gap = jam, gap
    return best


def new_jam(track_id: str, epoch: int, title: str, artist: str, now: float) -> dict:
    jam = {"key": secrets.token_hex(8), "name": "", "id": track_id, "epoch": epoch,
           "title": title[:120] or track_id, "artist": artist[:80],
           "started": now, "empty_since": 0.0, "people": {}, "seq": 1}
    # En una jam suena UNA cosa y la oyen todos a la vez: eso es lo que la hace
    # una jam y no una lista de gente que casualmente escucha algo. Quien pone
    # una cancion la pone para la sala, y el nombre ("metal") es una etiqueta,
    # no una norma: dentro de "metal" se puede poner una salsa perfectamente.
    # `people` guarda de cada quien hasta cuando vale su latido y por que turno
    # va, que es lo que distingue "quiero cambiar la cancion" de "todavia no me
    # ha llegado el cambio".
    _jams.append(jam)
    return jam


@app.post("/music/listening")
async def music_listening(username: str = Form(""), serverId: str = Form(""),
                          token: str = Form(""), id: str = Form(""),
                          epoch: int = Form(0), title: str = Form(""),
                          artist: str = Form(""), room: str = Form(""),
                          since: int = Form(-1), seq: int = Form(0),
                          paused: int = Form(0), pos: float = Form(0.0),
                          canfetch: int = Form(0), seconds: float = Form(0.0)):
    """Latido de quien esta escuchando, y de vuelta con quien lo esta.

    La sesion de Mojang se hace UNA vez y se cambia por un token corto: preguntarle
    a Mojang cada quince segundos seria maltratar su servidor y el nuestro.

    **El latido es tambien lo que se apunta**: cada quince segundos alguien dice
    "sigo en esta", y eso es exactamente un rato de escucha. De ahi salen todas
    las estadisticas sin pedirle nada mas a nadie.
    """
    now = time.time()
    name = None
    if token:
        entry = _tokens.get(token)
        if entry and entry[1] > now:
            name = entry[0]
    if name is None:
        profile, error = await verified_player(username, serverId)
        if error is not None:
            return error
        name = profile.get("name", username)
        token = secrets.token_hex(16)
        _tokens[token] = (name, now + TOKEN_TTL)

    prune_jams(now)
    answer = {"token": token, "listeners": [], "room": "", "name": ""}
    if id and ID_RE.match(id):
        # La llave de la sala manda sobre la cancion: quien esta en el canal de
        # metal sigue en el canal de metal cuando cambia el tema, que es lo que
        # separa un sitio de una coincidencia.
        jam = jam_by_key(room) if room else None
        if jam is None and room:
            # La llave que trae el cliente manda: si dice que pertenece a esta
            # sala, la sala se levanta con esa llave aunque se hubiera quedado
            # vacia un momento. Entrar a un grupo guardado es exactamente esto,
            # sin crear nada ni volver a invitar a nadie.
            jam = revive(room, id, epoch, title, artist, now)
        if jam is None:
            jam = find_jam(id, epoch)
        if jam is None:
            leave_jams(name)
            jam = new_jam(id, epoch, title, artist, now)
        elif name not in jam["people"]:
            leave_jams(name)
            if jam["name"]:
                join_group(jam["key"], name, now)
        # Quien va al dia y aun asi trae otra cancion es que la esta poniendo
        # para la sala. Quien va por detras solo es que aun no se ha enterado.
        # Poner otra cancion Y mover la aguja son las dos cosas que cambian lo
        # que suena en la sala. **Un salto no es un cambio de pista**: el id es el
        # mismo y solo se mueve el instante, asi que mirando solo el id la sala
        # se quedaba con el instante viejo y devolvia a todo el mundo (incluido
        # quien salto) al sitio de antes. Se movia una vez y volvia sola.
        # Lo que hay que distinguir es **elegir** de **no haberse enterado
        # todavia**, y hacen falta las dos señales: quien va atrasado manda la
        # cancion ANTERIOR de la sala **y** un turno viejo. Con solo el turno, a
        # quien acababa de seguir un cambio no se le dejaba poner nada; con solo
        # la cancion, no se podia volver a la anterior a proposito.
        current_seq = jam.get("seq", 0)
        behind = seq < current_seq

        # **Pausar es de la sala, no de cada quien.** En una jam suena una cosa y
        # la oyen todos: si uno para, para la musica, no su copia de la musica.
        # Reanudar es entonces un SALTO al segundo donde se paro, que es algo que
        # la sala ya sabe repartir.
        #
        # Se distingue "yo paro" de "aun no me he enterado" igual que con las
        # canciones: quien va al dia y dice algo distinto de lo que hay, manda.
        if not behind:
            if paused and not jam.get("paused"):
                jam["paused"] = True
                jam["paused_at"] = max(0.0, pos)
                jam["seq"] = current_seq + 1
                did(jam, name, "pause", now)
            elif not paused and jam.get("paused"):
                jam["paused"] = False
                # La aguja vuelve justo donde se quedo: el instante de referencia
                # se recalcula desde ahora menos lo que llevaba sonando.
                jam["epoch"] = int((now - jam.get("paused_at", 0.0)) * 1000)
                jam["seq"] = current_seq + 1
                did(jam, name, "resume", now)
            current_seq = jam["seq"]
            behind = False
        if id == jam["id"]:
            # Misma cancion: si el instante se movio, alguien arrastro la aguja.
            # Solo vale de quien va al dia, o un cliente atrasado devolveria a
            # todos a donde estaba.
            if abs(epoch - jam.get("epoch", 0)) > JAM_WINDOW_MS and not behind:
                set_track(jam, id, epoch, title, artist, seconds)
                did(jam, name, "seek", now)
        elif not (id == jam.get("prev_id") and behind):
            set_track(jam, id, epoch, title, artist, seconds)
            did(jam, name, "track", now)
        # A room that started with this song (new_jam, revive) learns its length
        # from the first beat that brings one.
        if id == jam["id"] and 0 < seconds < 6 * 3600 and not jam.get("seconds"):
            jam["seconds"] = seconds
        jam["people"][name] = {"until": now + LISTEN_TTL, "id": id, "epoch": epoch,
                               "seq": jam["seq"]}
        jam["empty_since"] = 0.0
        # **Juntos quiere decir la MISMA cancion en el MISMO segundo.** Casi
        # siempre sera toda la sala, porque para eso se sigue a quien pone; pero
        # durante los segundos en que alguien aun esta cambiando, no lo es, y
        # apuntarlo como si lo fuera seria inventarse el dato.
        others = sorted(w for w, sitting in jam["people"].items()
                        if w != name and sitting["id"] == id
                        and abs(sitting["epoch"] - epoch) <= JAM_WINDOW_MS)
        record_listen(name, id, title, artist, others, now)
        quiet_if_finished(jam, now)
        answer["listeners"] = sorted(w for w in jam["people"] if w != name)
        answer["room"] = jam["key"]
        answer["name"] = jam["name"]
        # Lo que suena en la sala. Si no es lo que tiene puesto quien pregunta,
        # su cliente se cambia a esto: en una jam se oye lo mismo a la vez.
        answer["track"] = jam["id"]
        answer["epoch"] = jam["epoch"]
        answer["title"] = jam["title"]
        answer["artist"] = jam["artist"]
        answer["seq"] = jam["seq"]
        answer["paused"] = bool(jam.get("paused"))
        answer["paused_at"] = jam.get("paused_at", 0.0)
        if jam.get("did"):
            answer["did"] = jam["did"]
        if since >= 0 and jam["name"]:
            messages, cursor = read_lines(jam["key"], since)
            answer["chat"] = messages
            answer["chat_next"] = cursor
    elif room:
        # **Estar en una sala sin escuchar nada es estar en la sala.** La
        # pertenencia viajaba solo con la cancion, asi que quien entraba por una
        # invitacion y no conseguia reproducir no estaba dentro para nadie: al
        # hablar le salia "you are not in that jam" con el nombre de la sala delante.
        # Se entra igual, y lo que suene se le dice para que pueda seguirlo.
        jam = jam_by_key(room) or revive(room, "", 0, "", "", now)
        if name not in jam["people"]:
            leave_jams(name)
            if jam["name"]:
                join_group(jam["key"], name, now)
        # Sin `id`: esta en la sala pero no suena nada suyo, asi que no cuenta
        # como que este escuchando y no entra en las estadisticas.
        jam["people"][name] = {"until": now + LISTEN_TTL, "id": "", "epoch": 0,
                               "seq": jam.get("seq", 0)}
        jam["empty_since"] = 0.0
        _last_beat.pop(name, None)
        quiet_if_nobody_listens(jam)
        quiet_if_finished(jam, now)
        answer["listeners"] = sorted(w for w in jam["people"] if w != name)
        answer["room"] = jam["key"]
        answer["name"] = jam["name"]
        answer["track"] = jam["id"]
        answer["epoch"] = jam["epoch"]
        answer["title"] = jam["title"]
        answer["artist"] = jam["artist"]
        answer["seq"] = jam.get("seq", 0)
        if since >= 0 and jam["name"]:
            messages, cursor = read_lines(jam["key"], since)
            answer["chat"] = messages
            answer["chat_next"] = cursor
    else:
        # Sin pista y sin sala es una despedida: se sale de todas las listas.
        leave_jams(name)
        _last_beat.pop(name, None)
    if canfetch and config.MUSIC_CACHE:
        job = job_for(name, now)
        if job is not None:
            answer["fetch"] = job
    return JSONResponse(answer)


def revive(key: str, track_id: str, epoch: int, title: str, artist: str,
           now: float) -> dict:
    """Vuelve a poner en pie una sala que alguien sigue creyendo suya.

    **Nunca devuelve None.** Antes solo revivia los grupos guardados, asi que
    una jam sin nombre que se quedaba un momento vacia (o que se poda entre dos
    latidos) **desaparecia debajo de quien seguia dentro**: su cliente pedia una
    sala que ya no existia y el servidor le contestaba con otra, o con ninguna.
    Desde fuera se veia como que las jams expulsaban a la gente sola.

    Si alguien sigue nombrando la llave, la sala existe: se levanta otra vez con
    **esa misma llave**, y con su nombre si estaba guardada.
    """
    # Con `track_id` vacio la sala se levanta sin nada sonando, que es lo que
    # pasa cuando el primero en volver solo quiere leer lo que se hablo.
    jam = new_jam(track_id, epoch, title, artist, now)
    jam["key"] = key
    row = group_row(key)
    if row is not None:
        jam["name"] = row[1]
    return jam


@app.post("/music/jam/name")
async def jam_name(username: str = Form(""), serverId: str = Form(""),
                   room: str = Form(""), name: str = Form("")):
    """Le pone nombre a una jam, o se lo quita.

    Cualquiera de dentro puede: una sala de tres personas escuchando lo mismo no
    necesita un dueño, y el que lo estropee esta estropeandoselo a gente con la
    que esta hablando.
    """
    profile, error = await verified_player(username, serverId)
    if error is not None:
        return error
    jam = jam_by_key(room)
    if jam is None:
        return PlainTextResponse("that jam no longer exists", status_code=404)
    who = profile.get("name", username)
    if who not in jam["people"]:
        return PlainTextResponse("you are not in that jam", status_code=403)
    clean = " ".join((name or "").split())[:JAM_NAME_MAX]
    jam["name"] = clean
    if clean:
        # Ponerle nombre es lo que la convierte en un grupo, y por eso es aqui
        # donde deja de vivir solo en memoria.
        save_group(jam, time.time())
    return JSONResponse({"room": jam["key"], "name": jam["name"]})


@app.post("/music/jam/say")
async def jam_say(username: str = Form(""), serverId: str = Form(""),
                  token: str = Form(""), room: str = Form(""), text: str = Form("")):
    """Un mensaje dentro de la jam.

    Acepta el mismo token corto que el latido: quien esta escuchando ya se
    identifico hace un rato, y volver a molestar a Mojang por cada frase seria
    tratar su servidor como si fuera nuestro.
    """
    now = time.time()
    who = None
    if token:
        entry = _tokens.get(token)
        if entry and entry[1] > now:
            who = entry[0]
    if who is None:
        profile, error = await verified_player(username, serverId)
        if error is not None:
            return error
        who = profile.get("name", username)
    jam = jam_by_key(room)
    if jam is None:
        return PlainTextResponse("that jam no longer exists", status_code=404)
    if who not in jam["people"]:
        return PlainTextResponse("you are not in that jam", status_code=403)
    body = " ".join((text or "").split())[:JAM_MESSAGE_MAX]
    if not body:
        return PlainTextResponse("an empty message is not a message", status_code=400)
    if not jam["name"]:
        return PlainTextResponse("give the jam a name to chat in it",
                                 status_code=409)
    cursor = save_line(jam["key"], who, body, now)
    return JSONResponse({"ok": True, "next": cursor})


def token_holder(request):
    """Who the short music token in the request belongs to, or None."""
    token = request.headers.get("X-WaveChat-Token", "")
    entry = _tokens.get(token) if token else None
    return entry[0] if entry and entry[1] > time.time() else None


def is_member(key: str, who: str) -> bool:
    with _db_lock:
        return _db.execute("SELECT 1 FROM group_members WHERE key = ? AND player = ?",
                           (key, who)).fetchone() is not None


@app.post("/music/session")
async def music_session(username: str = Form(""), serverId: str = Form("")):
    """The short token, for whoever is not listening to anything right now.

    The list of your groups and what was said in them are yours: reading them
    takes this token (the one the heartbeat already gives to listeners), so
    Mojang is asked once and not on every look.
    """
    profile, error = await verified_player(username, serverId)
    if error is not None:
        return error
    token = secrets.token_hex(16)
    _tokens[token] = (profile.get("name", username), time.time() + TOKEN_TTL)
    return JSONResponse({"token": token})


@app.get("/music/jam/chat")
async def jam_chat(request: Request, room: str = "", since: int = 0):
    """Lo dicho en un grupo, para quien es parte de el.

    Se lee del disco y no de la jam viva a proposito: la gracia de un grupo es
    poder abrirlo mañana y encontrar lo que se hablo, sin que nadie tenga que
    estar escuchando nada en ese momento. Antes se leia sin identificarse; con
    la lista de grupos de cualquiera a la vista, eso era leer chats ajenos.
    """
    who = token_holder(request)
    if who is None:
        return PlainTextResponse("identify yourself first", status_code=401)
    if group_row(room) is None:
        return JSONResponse({"messages": [], "next": 0, "gone": True})
    if not is_member(room, who):
        return PlainTextResponse("you are not in that group", status_code=403)
    messages, cursor = read_lines(room, since)
    return JSONResponse({"messages": messages, "next": cursor})


@app.get("/music/groups")
async def music_groups(request: Request, name: str = ""):
    """Los grupos de quien pregunta, esten vivos ahora o no.

    Es la lista a la que se vuelve: "el grupo con Hugo y Pyra" sigue aqui aunque
    lleve una semana callado, y entrar es revivirlo. Solo los propios: antes
    bastaba un nombre para ver los grupos (y sus llaves) de cualquiera.
    """
    who = token_holder(request)
    if who is None:
        return PlainTextResponse("identify yourself first", status_code=401)
    now = time.time()
    prune_jams(now)
    with _db_lock:
        rows = _db.execute(
            "SELECT g.key, g.name, g.created, g.active, m.seen FROM groups g "
            "JOIN group_members m ON m.key = g.key AND m.player = ? "
            "ORDER BY g.active DESC LIMIT 50", (who,)).fetchall()
        out = []
        for key, group_name, created, active, seen in rows:
            members = [r[0] for r in _db.execute(
                "SELECT player FROM group_members WHERE key = ? ORDER BY player",
                (key,)).fetchall()]
            unread = _db.execute(
                "SELECT COUNT(*) FROM group_chat WHERE key = ? AND rowid > ?",
                (key, seen)).fetchone()[0]
            live = jam_by_key(key)
            out.append({
                "key": key, "name": group_name, "members": members,
                "active": active * 1000, "unread": unread,
                "here": sorted(live["people"]) if live else [],
                "title": live["title"] if live else "",
            })
    return JSONResponse({"groups": out})


@app.post("/music/jam/seen")
async def jam_seen(username: str = Form(""), serverId: str = Form(""),
                   token: str = Form(""), room: str = Form(""), at: int = Form(0)):
    """Marca hasta donde ha leido alguien, para poder decir cuantos hay nuevos."""
    now = time.time()
    who = None
    if token:
        entry = _tokens.get(token)
        if entry and entry[1] > now:
            who = entry[0]
    if who is None:
        profile, error = await verified_player(username, serverId)
        if error is not None:
            return error
        who = profile.get("name", username)
    with _db_lock:
        _db.execute("UPDATE group_members SET seen = ? WHERE key = ? AND player = ? "
                    "AND seen < ?", (at, room, who, at))
        _db.commit()
    return JSONResponse({"ok": True})


@app.get("/music/jams")
async def music_jams():
    """Las jams vivas ahora mismo, para poder elegir a cual unirse.

    Devuelve el instante de arranque porque **eso es la sesion**: con la pista y
    el instante, quien se une cae en el mismo segundo que los demas sin que haya
    que coordinar nada.
    """
    now = time.time()
    prune_jams(now)
    jams = []
    # Las que tienen nombre primero: son sitios a los que alguien decidio ir, y
    # eso pesa mas que cuanta gente haya caido junta por casualidad.
    for jam in sorted(_jams, key=lambda j: (not j["name"], -len(j["people"]), j["started"])):
        art = MUSIC_DIR / (jam["id"] + ".png")
        jams.append({
            "key": jam["key"],
            "name": jam["name"],
            "id": jam["id"],
            "epoch": jam["epoch"],
            "title": jam["title"],
            "artist": jam["artist"],
            "art": jam["id"] + ".png" if art.is_file() else "",
            "listeners": sorted(jam["people"]),
            "since": int(jam["started"] * 1000),
            "chat": chat_count(jam["key"]) if jam["name"] else 0,
        })
    return JSONResponse({"jams": jams})


# Lo que alguien pidio y no pudo bajar por su cuenta. YouTube rechaza a algunas
# conexiones domesticas ("confirma que no eres un bot") y a quien le toca no
# puede añadir musica de ninguna manera. Pero **otro jugador si puede**, y ya
# hay un latido pasando por aqui cada pocos segundos: basta con dejarle el
# recado a quien si pueda.
_wanted: dict[str, dict] = {}
WANT_TTL = 300


@app.post("/music/want")
async def music_want(username: str = Form(""), serverId: str = Form(""),
                     token: str = Form(""), id: str = Form(""), query: str = Form(""),
                     title: str = Form("")):
    if not config.MUSIC_CACHE:
        return NO_CACHE()
    """Deja el recado: "no puedo bajar esta, que la baje alguien"."""
    now = time.time()
    who = None
    if token:
        entry = _tokens.get(token)
        if entry and entry[1] > now:
            who = entry[0]
    if who is None:
        profile, error = await verified_player(username, serverId)
        if error is not None:
            return error
        who = profile.get("name", username)
    if not ID_RE.match(id or ""):
        return PlainTextResponse("id invalido", status_code=400)
    if (MUSIC_DIR / (id + ".ogg")).is_file():
        return JSONResponse({"ok": True, "already": True})
    for key in [k for k, v in _wanted.items() if now - v["at"] > WANT_TTL]:
        _wanted.pop(key, None)
    _wanted[id] = {"by": who, "query": (query or id)[:400], "title": title[:120],
                   "at": now, "given": ""}
    return JSONResponse({"ok": True})


def job_for(who: str, now: float) -> dict | None:
    """Un recado para quien SI puede bajar, si hay alguno pendiente."""
    for track_id, want in list(_wanted.items()):
        if (MUSIC_DIR / (track_id + ".ogg")).is_file():
            _wanted.pop(track_id, None)
            continue
        if want["by"] == who:
            # Quien lo pidio es justamente quien no puede.
            continue
        if want["given"] and want["given"] != who and now - want["at"] < 60:
            # Ya se lo estamos pidiendo a otro; no vale la pena que dos personas
            # bajen lo mismo a la vez.
            continue
        want["given"] = who
        want["at"] = now
        return {"id": track_id, "query": want["query"], "title": want["title"],
                "by": want["by"]}
    return None


@app.get("/music/find")
async def music_find(q: str = ""):
    if not config.MUSIC_CACHE:
        return NO_CACHE()
    """Busca entre lo que YA esta en el servidor, por titulo o artista.

    Es lo que permite que alguien sin yt-dlp pueda poner musica: no puede traer
    una cancion nueva, pero si sonar cualquiera que otro haya traido antes. Solo
    devuelve titulos, asi que no hace falta identificarse.
    """
    needle = (q or "").strip().lower()
    found = []
    try:
        entries = sorted(MUSIC_DIR.glob("*.json"))
    except FileNotFoundError:
        entries = []
    for entry in entries:
        try:
            meta = json.loads(entry.read_text())
        except Exception:
            continue
        if not (MUSIC_DIR / (meta.get("id", "") + ".ogg")).is_file():
            continue
        haystack = (meta.get("title", "") + " " + meta.get("artist", "")).lower()
        if not needle or needle in haystack:
            found.append(meta)
        if len(found) >= 30:
            break
    return JSONResponse({"tracks": found})


@app.get("/music/stats")
async def music_stats(days: int = 0, name: str = "", limit: int = 10):
    """Lo que ha sonado aqui: quien, que, de quien y con quien.

    `days=0` es "desde siempre", que es lo que se quiere ver casi siempre. Con
    `name` ademas vienen las cifras de esa persona, para no tener que pedir dos
    veces lo mismo desde el juego.
    """
    limit = max(1, min(25, limit))
    since = 0 if days <= 0 else int(time.time()) - days * 86400
    with _db_lock:
        def rows(sql, *args):
            return _db.execute(sql, args).fetchall()

        total = rows("SELECT COALESCE(SUM(seconds), 0), COUNT(DISTINCT player) "
                     "FROM listens WHERE at >= ?", since)[0]
        top_tracks = rows(
            "SELECT l.track, COALESCE(s.title, l.track), COALESCE(s.artist, ''), "
            "       SUM(l.seconds), COALESCE(MAX(s.plays), 0) "
            "FROM listens l LEFT JOIN songs s ON s.id = l.track "
            "WHERE l.at >= ? GROUP BY l.track ORDER BY SUM(l.seconds) DESC LIMIT ?",
            since, limit)
        top_artists = rows(
            "SELECT COALESCE(NULLIF(s.artist, ''), '?'), SUM(l.seconds) "
            "FROM listens l JOIN songs s ON s.id = l.track "
            "WHERE l.at >= ? AND s.artist <> '' "
            "GROUP BY LOWER(s.artist) ORDER BY SUM(l.seconds) DESC LIMIT ?",
            since, limit)
        top_listeners = rows(
            "SELECT player, SUM(seconds) FROM listens WHERE at >= ? "
            "GROUP BY player ORDER BY SUM(seconds) DESC LIMIT ?", since, limit)
        top_adders = rows(
            "SELECT added_by, COUNT(*) FROM songs WHERE added_by IS NOT NULL "
            "AND added_by <> '' GROUP BY added_by ORDER BY COUNT(*) DESC LIMIT ?", limit)
        duos = rows("SELECT a, b, seconds FROM together ORDER BY seconds DESC LIMIT ?", limit)
        by_hour = [0.0] * 24
        for hour, seconds in rows(
                "SELECT CAST(strftime('%H', at, 'unixepoch', 'localtime') AS INTEGER), "
                "SUM(seconds) FROM listens WHERE at >= ? GROUP BY 1", since):
            by_hour[int(hour)] = round(seconds / 60, 1)

        mine = None
        if name:
            mine_total = rows("SELECT COALESCE(SUM(seconds), 0) FROM listens "
                              "WHERE player = ? AND at >= ?", name, since)[0][0]
            mine_tracks = rows(
                "SELECT COALESCE(s.title, l.track), COALESCE(s.artist, ''), SUM(l.seconds) "
                "FROM listens l LEFT JOIN songs s ON s.id = l.track "
                "WHERE l.player = ? AND l.at >= ? GROUP BY l.track "
                "ORDER BY SUM(l.seconds) DESC LIMIT 5", name, since)
            mine_artists = rows(
                "SELECT COALESCE(NULLIF(s.artist, ''), '?'), SUM(l.seconds) "
                "FROM listens l JOIN songs s ON s.id = l.track "
                "WHERE l.player = ? AND l.at >= ? AND s.artist <> '' "
                "GROUP BY LOWER(s.artist) ORDER BY SUM(l.seconds) DESC LIMIT 5", name, since)
            mine_duo = rows("SELECT a, b, seconds FROM together WHERE a = ? OR b = ? "
                            "ORDER BY seconds DESC LIMIT 1", name, name)
            mine = {
                "player": name,
                "minutes": round(mine_total / 60, 1),
                "added": rows("SELECT COUNT(*) FROM songs WHERE added_by = ?", name)[0][0],
                "tracks": [{"title": r[0], "artist": r[1], "minutes": round(r[2] / 60, 1)}
                           for r in mine_tracks],
                "artists": [{"artist": r[0], "minutes": round(r[1] / 60, 1)}
                            for r in mine_artists],
                "duo": ({"with": mine_duo[0][1] if mine_duo[0][0] == name else mine_duo[0][0],
                         "minutes": round(mine_duo[0][2] / 60, 1)} if mine_duo else None),
            }

    return JSONResponse({
        "minutes": round(total[0] / 60, 1),
        "people": total[1],
        "songs": len(list(MUSIC_DIR.glob("*.ogg"))) if MUSIC_DIR.is_dir() else 0,
        "tracks": [{"id": r[0], "title": r[1], "artist": r[2],
                    "minutes": round(r[3] / 60, 1), "plays": r[4]} for r in top_tracks],
        "artists": [{"artist": r[0], "minutes": round(r[1] / 60, 1)} for r in top_artists],
        "listeners": [{"player": r[0], "minutes": round(r[1] / 60, 1)} for r in top_listeners],
        "adders": [{"player": r[0], "songs": r[1]} for r in top_adders],
        "duos": [{"a": r[0], "b": r[1], "minutes": round(r[2] / 60, 1)} for r in duos],
        "by_hour": by_hour,
        "me": mine,
    })


@app.get("/music/health")
async def health():
    try:
        files = [f for f in MUSIC_DIR.iterdir() if f.suffix == ".ogg"]
        used = sum(f.stat().st_size for f in files)
    except FileNotFoundError:
        files, used = [], 0
    return {
        "ok": True,
        "tracks": len(files),
        "mb": round(used / 1048576, 1),
        "ytdlp": shutil.which(YTDLP) is not None or Path(YTDLP).is_file(),
    }
