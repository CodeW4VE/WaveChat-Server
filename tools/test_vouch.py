#!/usr/bin/env python3
"""Las notas firmadas, y sobre todo las que hay que rechazar.

Un verificador solo vale por lo que NO deja pasar, asi que casi todo esto son
intentos de colarse: la firma cambiada, el contenido cambiado sin tocar la
firma, la nota caducada, la que dura un ano, la repetida, y la que llega a un
hub que no tiene secreto.

    tools/test_vouch.py
"""
import base64
import hmac
import json
import sys
import time
from hashlib import sha256
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from hub.vouch import Replays, verify  # noqa: E402

failures = 0
SECRET = b"un secreto cualquiera"
UUID = "466a0fbd7b87431cab58c1887f577deb"


def check(what, ok, detail=""):
    global failures
    print(("  ok    " if ok else "  FALLA ") + what
          + (("  -> " + str(detail)) if detail and not ok else ""))
    if not ok:
        failures += 1


def b64(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def mint(secret=SECRET, uuid=UUID, name="TVTvirus", expires=None, nonce=None,
         version="wc1"):
    """Lo mismo que hace UploadToken.java, para poder romperlo a mano."""
    payload = json.dumps({
        "u": uuid,
        "n": name,
        "e": int(time.time() + 120) if expires is None else expires,
        "j": nonce or ("%016x" % int(time.time() * 1e6)),
    }, separators=(",", ":"))
    body = version + "." + b64(payload.encode())
    mac = hmac.new(secret, body.encode(), sha256).digest()
    return body + "." + b64(mac)


def fresh():
    """Un registro de nonces por prueba, para que no se pisen entre ellas."""
    return Replays()


print("\nLo que tiene que pasar")
profile, why = verify(mint(), SECRET, replays=fresh())
check("una nota bien firmada identifica al jugador",
      profile == {"id": UUID, "name": "TVTvirus"}, why or profile)

profile, why = verify(mint(name="Hugo"), SECRET, replays=fresh())
check("el nombre viaja dentro de la nota", profile and profile["name"] == "Hugo", why)

print("\nLo que no")
profile, why = verify(mint(secret=b"otro secreto"), SECRET, replays=fresh())
check("firmada con otro secreto", profile is None, profile)

token = mint()
head, payload, mac = token.split(".")
otro = json.dumps({"u": "0" * 32, "n": "Ladron", "e": int(time.time() + 120),
                   "j": "abc"}, separators=(",", ":"))
profile, why = verify(head + "." + b64(otro.encode()) + "." + mac, SECRET,
                      replays=fresh())
check("contenido cambiado con la firma original", profile is None, profile)

profile, why = verify(mint(expires=int(time.time()) - 3600), SECRET, replays=fresh())
check("caducada hace una hora", profile is None, profile)

profile, why = verify(mint(expires=int(time.time()) + 86400 * 365), SECRET,
                      replays=fresh())
check("valida durante un ano (el techo lo pone quien verifica)",
      profile is None, profile)

seen = fresh()
token = mint()
first, _ = verify(token, SECRET, replays=seen)
second, why = verify(token, SECRET, replays=seen)
check("la misma nota dos veces", first is not None and second is None, second)

profile, why = verify(mint(), "", replays=fresh())
check("un hub sin secreto no cree a nadie", profile is None, profile)

profile, why = verify("", SECRET, replays=fresh())
check("una nota vacia", profile is None, profile)

profile, why = verify("wc1." + b64(b"esto no es json") + ".x", SECRET, replays=fresh())
check("contenido que no es JSON", profile is None, profile)

profile, why = verify(mint(version="wc9"), SECRET, replays=fresh())
check("una version que no conocemos", profile is None, profile)

profile, why = verify(mint(uuid="no-es-un-uuid"), SECRET, replays=fresh())
check("un uuid que no es un uuid", profile is None, profile)

profile, why = verify(mint(name="x" * 40), SECRET, replays=fresh())
check("un nombre de cuarenta caracteres", profile is None, profile)

profile, why = verify("wc1." + b64(b'{"u":"' + UUID.encode() + b'"}') + ".x",
                      SECRET, replays=fresh())
check("le faltan campos", profile is None, profile)

profile, why = verify("a.b", SECRET, replays=fresh())
check("no tiene tres partes", profile is None, profile)

profile, why = verify(mint() + "x" * 2000, SECRET, replays=fresh())
check("una nota de dos mil caracteres", profile is None, profile)

print("\nEl reloj")
profile, why = verify(mint(expires=int(time.time()) - 30), SECRET, replays=fresh())
check("caducada hace 30s se acepta (relojes que no coinciden)",
      profile is not None, why)

print("\nLa memoria de nonces no crece para siempre")
seen = Replays()
past = int(time.time()) - 1
for i in range(10050):
    seen.first_time("viejo-%d" % i, past)
seen.first_time("nuevo", time.time() + 60)
check("los caducados se tiran al pasar el limite", len(seen._seen) < 10050,
      len(seen._seen))

print("\n%d fallos" % failures)
sys.exit(1 if failures else 0)
