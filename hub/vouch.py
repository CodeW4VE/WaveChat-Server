"""Notas firmadas: el servidor de Minecraft diciendo quien es un jugador.

Hasta ahora, para subir una imagen el cliente hacia el baile de Mojang: se
inventaba un `serverId`, se unia con el a los servidores de sesion, y aca se le
preguntaba a Mojang quien se habia unido con ese id. Funciona, pero cuesta caro:
cada subida depende de que Mojang este arriba (ya ha contestado 503), y el hub
tiene que guardar una copia de la whitelist para saber si esa cuenta ademas
puede.

Todo eso para averiguar algo que el servidor ya sabe con certeza. El jugador
esta CONECTADO. Paso la autenticacion hace rato, y estar en la whitelist no es
algo que haya que consultar: es algo que ya ocurrio. Asi que ahora el servidor
lo dice, y lo firma.

Formato (`UploadToken.java` escribe esto):

    wc1.<payload base64url>.<hmac base64url>

`payload` es un JSON pequeno con el uuid, el nombre, cuando caduca y un nonce.
Es texto legible a proposito: son dos programas en dos lenguajes los que tienen
que ponerse de acuerdo, y una linea que una persona puede leer en un log se
depura; un binario empaquetado hay que reimplementarlo para mirarlo.

⚠️ La forma exacta de la confianza, dicha en claro: **cualquiera que tenga el
secreto puede firmar una nota por cualquier jugador**. Eso es correcto (el
servidor ya puede hablar en nombre de quien quiera), pero significa que el
secreto ES la identidad del servidor, y que un hub sin secreto configurado
tiene que RECHAZAR las notas en vez de creerselas.
"""
import base64
import hmac
import json
import threading
import time
from hashlib import sha256

VERSION = "wc1"

# Cuanto se tolera de reloj corrido entre el servidor y el hub. Son dos
# maquinas distintas y nadie promete que esten sincronizadas al segundo.
CLOCK_SKEW_SECONDS = 60

# Techo a la vida de una nota, mire lo que mire el `e` que trae dentro. Sin
# esto, un servidor (o alguien con el secreto) podria emitir una nota valida
# durante un ano, y el nonce que la hace de un solo uso habria que recordarlo
# durante ese ano.
MAX_LIFETIME_SECONDS = 600

# Un token de 200 caracteres es lo normal; esto es sitio para que el formato
# crezca sin que sea sitio para mandar un megabyte.
MAX_TOKEN_CHARS = 1024


class Replays:
    """Los nonces ya vistos, para que una nota valga UNA vez.

    Se limpia sola: un nonce solo hace falta recordarlo mientras su nota
    podria seguir siendo valida, y eso lo acota `MAX_LIFETIME_SECONDS`. Sin la
    limpieza esto seria una fuga de memoria con forma de medida de seguridad.
    """

    def __init__(self):
        self._seen = {}
        self._lock = threading.Lock()

    def first_time(self, nonce, expires_at):
        now = time.time()
        with self._lock:
            if len(self._seen) > 10000:
                for key, until in list(self._seen.items()):
                    if until <= now:
                        del self._seen[key]
            if self._seen.get(nonce, 0) > now:
                return False
            self._seen[nonce] = expires_at
            return True


_replays = Replays()


def _b64(data):
    """base64url sin relleno, que es lo que escribe el lado Java."""
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def verify(token, secret, now=None, replays=None):
    """Comprueba una nota. Devuelve (perfil, None) o (None, motivo).

    El motivo es para el log del hub, no para el jugador: a quien sube una
    imagen no se le explica por que fallo una firma.
    """
    if not secret:
        # Sin secreto no se verifica NADA. Un hub sin secreto que aceptara
        # notas estaria aceptando cualquier cosa que traiga la forma correcta.
        return None, "this hub has no signing secret configured"
    if not token or len(token) > MAX_TOKEN_CHARS:
        return None, "empty or too long note"

    parts = token.split(".")
    if len(parts) != 3:
        return None, "the note does not have three parts"
    version, payload_b64, mac_b64 = parts
    if version != VERSION:
        return None, "version de nota desconocida: %r" % version[:16]

    body = version + "." + payload_b64
    if isinstance(secret, str):
        secret = secret.encode("utf-8")
    expected = hmac.new(secret, body.encode("utf-8"), sha256).digest()
    try:
        given = _b64(mac_b64)
    except Exception:
        return None, "the signature is not base64"
    # compare_digest y no ==, para no ir diciendo por donde deja de coincidir.
    if not hmac.compare_digest(expected, given):
        return None, "the signature does not match"

    # Solo despues de comprobar la firma se mira lo de dentro. Al reves seria
    # parsear JSON que no sabemos de quien viene.
    try:
        payload = json.loads(_b64(payload_b64).decode("utf-8"))
    except Exception:
        return None, "the note content is not JSON"
    if not isinstance(payload, dict):
        return None, "the note content is not an object"

    uuid = str(payload.get("u", ""))
    name = str(payload.get("n", ""))
    nonce = str(payload.get("j", ""))
    expires = payload.get("e")
    if not uuid or not name or not nonce or not isinstance(expires, (int, float)):
        return None, "the note is missing a field"
    if len(uuid) != 32 or any(c not in "0123456789abcdefABCDEF" for c in uuid):
        return None, "the note uuid is not a uuid"
    if len(name) > 16:
        return None, "the note name is too long"

    now = time.time() if now is None else now
    if expires < now - CLOCK_SKEW_SECONDS:
        return None, "la nota caduco"
    if expires > now + MAX_LIFETIME_SECONDS + CLOCK_SKEW_SECONDS:
        # Una nota que it is too long se rechaza aunque este bien firmada: es
        # la unica forma de que el limite lo ponga el que verifica y no el que
        # firma.
        return None, "the note is valid for too long"

    seen = _replays if replays is None else replays
    if not seen.first_time(nonce, expires):
        return None, "that note was already used"

    return {"id": uuid.lower(), "name": name}, None
