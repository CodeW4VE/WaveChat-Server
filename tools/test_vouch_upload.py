#!/usr/bin/env python3
"""Una subida entera aceptada por la firma del servidor, sin tocar a Mojang.

`test_vouch.py` prueba el verificador y `test_cross_sign.py` prueba que el Java
y el Python hablen el mismo formato. Falta la unica pregunta que le importa a
quien manda una captura: **¿entra la imagen?** Aca se levanta el hub de verdad
(FastAPI, sus rutas de siempre) y se sube un PNG con una nota firmada y nada
mas: sin username, sin serverId, y con la whitelist VACIA a proposito.

Que la whitelist este vacia es medio test: si la firma no bastara de verdad,
esa subida tendria que fallar.

    tools/test_hub.py     <- necesita fastapi y httpx; esto tambien
"""
import base64
import hmac
import importlib
import json
import os
import shutil
import sys
import tempfile
import time
from hashlib import sha256
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SECRET = "el secreto de este servidor"
UUID = "466a0fbd7b87431cab58c1887f577deb"

# Un PNG de 1x1 de verdad: el hub mira lo que le llega, no el nombre.
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmM"
    "IQAAAABJRU5ErkJggg==")

failures = 0


def check(what, ok, detail=""):
    global failures
    print(("  ok    " if ok else "  FALLA ") + what
          + (("  -> " + str(detail)) if detail and not ok else ""))
    if not ok:
        failures += 1


def load(**environment):
    home = Path(tempfile.mkdtemp(prefix="hub-vouch-"))
    shutil.copytree(ROOT / "hub", home / "hub",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc",
                                                  "config.json"))
    (home / "server").mkdir()
    # Vacia a proposito: con una nota firmada no se mira.
    (home / "server" / "whitelist.json").write_text("[]")
    for key in [k for k in os.environ if k.startswith("W4VE_")]:
        del os.environ[key]
    os.environ["W4VE_SERVER_ROOT"] = str(home)
    os.environ["W4VE_DATA_DIR"] = str(home / "data")
    os.environ.update(environment)
    sys.path.insert(0, str(home))
    for name in [n for n in list(sys.modules) if n.startswith("hub")]:
        del sys.modules[name]
    return home, importlib.import_module("hub.main")


def client(module):
    from fastapi.testclient import TestClient
    return TestClient(module.app)


def note(secret=SECRET, name="TVTvirus", expires=None):
    payload = json.dumps({
        "u": UUID, "n": name,
        "e": int(time.time() + 120) if expires is None else expires,
        "j": "%024x" % int(time.time() * 1e6),
    }, separators=(",", ":"))
    body = "wc1." + base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")
    mac = hmac.new(secret.encode(), body.encode(), sha256).digest()
    return body + "." + base64.urlsafe_b64encode(mac).decode().rstrip("=")


print("\nUn hub que comparte secreto con su servidor")
home, hub = load(W4VE_PUBLIC_URL="https://chat.example.com",
                 W4VE_UPLOAD_SECRET=SECRET)
api = client(hub)

answer = api.post("/v1/api/upload",
                  data={"vouch": note(), "caption": "hola"},
                  files={"file": ("captura.png", PNG, "image/png")})
check("la imagen entra solo con la nota firmada", answer.status_code == 200,
      "%s %s" % (answer.status_code, answer.text[:120]))
if answer.status_code == 200:
    # El hub contesta texto plano corto; la URL la arma el cliente con lo que
    # ya sabe del hub. Lo que se comprueba es que dijo que si.
    check("y contesta que si", answer.text.strip() == "ok", answer.text[:120])
    saved = list((Path(os.environ["W4VE_DATA_DIR"]) / "media").glob("*"))
    check("y la imagen esta en el disco", len(saved) == 1, saved)

print("\nUn hub sin Discord no llama a un bot que no existe")
answer = api.post("/v1/api/upload", data={"vouch": note()},
                  files={"file": ("otra.png", PNG, "image/png")})
check("la subida termina bien igual", answer.status_code == 200,
      "%s %s" % (answer.status_code, answer.text[:120]))

print("\nY lo que no se cuela")
answer = api.post("/v1/api/upload",
                  data={"vouch": note(secret="otro secreto")},
                  files={"file": ("captura.png", PNG, "image/png")})
check("una nota firmada con otro secreto", answer.status_code == 401,
      answer.status_code)

answer = api.post("/v1/api/upload",
                  data={"vouch": note(expires=int(time.time()) - 3600)},
                  files={"file": ("captura.png", PNG, "image/png")})
check("una nota caducada", answer.status_code == 401, answer.status_code)

used = note()
api.post("/v1/api/upload", data={"vouch": used},
         files={"file": ("una.png", PNG, "image/png")})
answer = api.post("/v1/api/upload", data={"vouch": used},
                  files={"file": ("otra.png", PNG, "image/png")})
check("la misma nota dos veces", answer.status_code == 401, answer.status_code)

print("\nUn hub SIN secreto no se cree ninguna nota")
home, hub = load(W4VE_PUBLIC_URL="https://chat.example.com")
api = client(hub)
answer = api.post("/v1/api/upload", data={"vouch": note()},
                  files={"file": ("captura.png", PNG, "image/png")})
check("aunque venga bien firmada", answer.status_code == 401, answer.status_code)

print("\nY el camino viejo sigue entero")
home, hub = load(W4VE_PUBLIC_URL="https://chat.example.com",
                 W4VE_UPLOAD_SECRET=SECRET)
api = client(hub)
answer = api.post("/v1/api/upload",
                  data={"username": "TVTvirus", "serverId": "a" * 32},
                  files={"file": ("captura.png", PNG, "image/png")})
# 401 o 503 segun conteste Mojang: lo que importa es que NO es un 400 de
# "datos invalidos", o sea que la peticion siguio existiendo tal cual era.
check("una subida sin nota sigue yendo por Mojang",
      answer.status_code in (401, 403, 503), answer.status_code)

print("\nLa misma imagen dos veces seguidas sale una vez (13-dic, PyraLeft)")
home, hub = load(W4VE_PUBLIC_URL="https://chat.example.com",
                 W4VE_UPLOAD_SECRET=SECRET)
upload_module = sys.modules["hub.upload"]


class CountingBridge:
    def __init__(self, fail_first=False):
        self.calls, self.fail_first = [], fail_first

    def private_destination(self, destination):
        return False

    async def publish_upload(self, *args):
        self.calls.append(args)
        if self.fail_first and len(self.calls) == 1:
            raise RuntimeError("Discord se cayo")


counting = CountingBridge()
upload_module.own_bridge = lambda: counting
api = client(hub)
for _ in range(2):
    answer = api.post("/v1/api/upload", data={"vouch": note()},
                      files={"file": ("doble.png", PNG, "image/png")})
check("el segundo envio contesta que si", answer.status_code == 200 and answer.text == "ok",
      "%s %s" % (answer.status_code, answer.text[:80]))
check("pero se reparte una sola vez", len(counting.calls) == 1, len(counting.calls))
answer = api.post("/v1/api/upload", data={"vouch": note(), "discordChannel": "123456789"},
                  files={"file": ("doble.png", PNG, "image/png")})
check("a otro canal es otro envio", len(counting.calls) == 2, len(counting.calls))

counting = CountingBridge(fail_first=True)
upload_module.own_bridge = lambda: counting
upload_module._sent_recently.clear()
upload_module._recent.clear()   # el limite por minuto no es lo que se prueba aca
first = api.post("/v1/api/upload", data={"vouch": note()},
                 files={"file": ("reintento.png", PNG, "image/png")})
again = api.post("/v1/api/upload", data={"vouch": note()},
                 files={"file": ("reintento.png", PNG, "image/png")})
check("si el primero fallo, el reintento sale", first.status_code == 502 and again.status_code == 200
      and len(counting.calls) == 2, "%s %s %d" % (first.status_code, again.status_code, len(counting.calls)))

print("\n%d fallos" % failures)
sys.exit(1 if failures else 0)
