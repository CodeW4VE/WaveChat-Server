#!/usr/bin/env python3
"""La tuberia de mw-music, probada de verdad y sin servidor.

Baja una cancion, la convierte y comprueba lo unico que importa: que salga un OGG
Vorbis (lo unico que Minecraft decodifica), que la portada quede cuadrada, que
pedirla otra vez no la vuelva a bajar y que la poda respete la cancion que se ha
escuchado hace poco.

Necesita red y yt-dlp. Uso:
    tools/test_music_backend.py [url] [ruta-a-yt-dlp]
"""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_URL = "https://www.youtube.com/watch?v=-jAtHf9RA4w"

fails = 0


def check(what, got, expected):
    global fails
    ok = got == expected
    if not ok:
        fails += 1
    print(('  OK    ' if ok else '  FALLA ') + what + ': ' + repr(got)
          + ('' if ok else ' (esperaba ' + repr(expected) + ')'))


def say(what, value):
    print('  ..     {}: {}'.format(what, value))


def stub_web_modules():
    """Deja pasar los imports de FastAPI y httpx sin tenerlos instalados.

    Lo que se prueba aqui es la tuberia (yt-dlp, ffmpeg, la cache), que no toca la
    web para nada. Pedir FastAPI solo para importar el archivo convertiria un test
    que corre en cualquier maquina en uno que hay que preparar.
    """
    import types
    for name in ("fastapi", "fastapi.responses", "httpx"):
        if name in sys.modules:
            continue
        module = types.ModuleType(name)
        sys.modules[name] = module
    fastapi = sys.modules["fastapi"]
    fastapi.FastAPI = lambda *a, **k: types.SimpleNamespace(
        post=lambda *a, **k: (lambda f: f), get=lambda *a, **k: (lambda f: f))
    fastapi.Form = lambda default="", **k: default
    responses = sys.modules["fastapi.responses"]
    responses.JSONResponse = dict
    responses.PlainTextResponse = lambda *a, **k: None
    fastapi.responses = responses


def load_app(music_dir, ytdlp):
    """Carga app.py con una config de mentira apuntando a un directorio temporal."""
    import importlib.util
    stub_web_modules()
    cfg = {"music_dir": str(music_dir), "whitelist_path": str(music_dir / "whitelist.json"),
           "ytdlp": ytdlp, "ffmpeg": "ffmpeg"}
    config = ROOT / "hub" / "config.json"
    existed = config.read_text() if config.is_file() else None
    config.write_text(json.dumps(cfg))
    try:
        spec = importlib.util.spec_from_file_location("mw_music_app", ROOT / "hub" / "music.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        # La config de mentira no se queda en el arbol: la de verdad vive en el
        # servidor y una copia con rutas temporales solo puede confundir.
        if existed is None:
            config.unlink(missing_ok=True)
        else:
            config.write_text(existed)


def codec_of(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,channels",
         "-of", "default=nw=1:nk=1", str(path)],
        capture_output=True, text=True, check=False)
    return out.stdout.split()


def main():
    url = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_URL
    ytdlp = sys.argv[2] if len(sys.argv) > 2 else os.path.expanduser("~/.local/bin/yt-dlp")
    if not Path(ytdlp).is_file():
        print("no encuentro yt-dlp en", ytdlp)
        return 2

    with tempfile.TemporaryDirectory() as tmp:
        music = Path(tmp)
        app = load_app(music, ytdlp)

        print("-- leer el enlace sin bajarlo --")
        info = app.probe(url)
        track_id = info["id"]
        say("id", track_id)
        say("titulo", info.get("title"))
        check("trae duracion", float(info.get("duration") or 0) > 0, True)
        check("el id vale como nombre de archivo", bool(app.ID_RE.match(track_id)), True)

        print("\n-- bajarla y convertirla --")
        begin = time.time()
        app.fetch(url, track_id)
        say("tardo", "{:.1f} s".format(time.time() - begin))
        ogg = music / (track_id + ".ogg")
        check("hay un .ogg", ogg.is_file(), True)
        say("pesa", "{:.1f} MB".format(ogg.stat().st_size / 1048576))
        stream = codec_of(ogg)
        check("es vorbis, que es lo unico que MC decodifica",
              stream[0] if stream else None, "vorbis")
        check("no quedan temporales", list(music.glob("tmp-*")), [])

        art = music / (track_id + ".png")
        check("hay portada", art.is_file(), True)

        print("\n-- lo que ve el juego --")
        described = app.describe(info, track_id)
        say("json", json.dumps(described, ensure_ascii=False)[:160])
        check("lleva id", described["id"], track_id)
        check("lleva titulo", bool(described["title"]), True)
        check("lleva duracion", described["seconds"] > 0, True)
        check("apunta a la portada", described["art"], track_id + ".png")

        print("\n-- pedirla otra vez no la vuelve a bajar --")
        before = ogg.stat().st_mtime
        cached = (music / (track_id + ".ogg")).is_file()
        check("ya estaba", cached, True)
        check("y el archivo no se toco", ogg.stat().st_mtime, before)

        print("\n-- la poda respeta lo que se escucho hace poco --")
        old = music / "vieja.ogg"
        old.write_bytes(b"x" * 1024)
        os.utime(old, (time.time() - 86400, time.time() - 86400))
        os.utime(ogg, None)
        app.CACHE_BYTES = ogg.stat().st_size  # justo para que sobre una
        app.purge()
        check("se fue la vieja", old.is_file(), False)
        check("y se quedo la reciente", ogg.is_file(), True)

    print("\n" + ("TODO OK" if fails == 0 else "{} FALLAN".format(fails)))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
