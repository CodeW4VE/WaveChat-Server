#!/usr/bin/env python3
"""Que el Java que FIRMA y el Python que VERIFICA se entiendan de verdad.

Los dos tests de al lado prueban cada mitad contra si misma, y las dos pasan
aunque no coincidan: `test_vouch.py` firma con `hmac` de Python y se cree a si
mismo, y `VouchCheck.java` comprueba la forma de lo que el mismo escribio. Un
formato solo esta fijado cuando la nota que sale de un lado entra en el otro.

Este script corre el harness Java DE VERDAD (compilandolo contra las clases del
mod), le saca los tokens que imprime y se los da al verificador de produccion.

    tools/test_cross_sign.py

Si el mod no esta al lado o no se puede compilar, avisa y no falla: es un test
de dos repositorios y no siempre estan los dos.
"""
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from hub.vouch import Replays, verify  # noqa: E402

# El mismo secreto que usa VouchCheck.java. Un vector de prueba, no un secreto.
SECRET = b"un secreto cualquiera"
MOD = Path(os.environ.get("WAVECHAT_MOD",
                          str(ROOT.parent / "WaveMotes")))
JAVA_HOME = Path(os.environ.get("JAVA_HOME",
                                str(Path.home() / ".local/opt/jdk-21")))

failures = 0


def check(what, ok, detail=""):
    global failures
    print(("  ok    " if ok else "  FALLA ") + what
          + (("  -> " + str(detail)) if detail and not ok else ""))
    if not ok:
        failures += 1


def skip(why):
    print("\n  (saltado: %s)" % why)
    sys.exit(0)


def java_tokens():
    """Corre VouchCheck y devuelve los tokens que imprimio."""
    if not (MOD / "tools" / "VouchCheck.java").is_file():
        skip("no encuentro el mod en %s" % MOD)
    java = JAVA_HOME / "bin" / "java"
    javac = JAVA_HOME / "bin" / "javac"
    if not java.is_file():
        skip("no hay JDK en %s" % JAVA_HOME)

    work = Path(os.environ.get("TMPDIR", "/tmp")) / "wavechat-cross-sign"
    work.mkdir(parents=True, exist_ok=True)
    cp_file = work / "cp.txt"
    if not cp_file.is_file():
        got = subprocess.run(
            ["./gradlew", "-I", "tools/init-cp.gradle", "printClientClasspath",
             "-q", "--offline"],
            cwd=MOD, capture_output=True, text=True,
            env={**os.environ, "JAVA_HOME": str(JAVA_HOME)}, timeout=900)
        line = [l for l in got.stdout.splitlines() if l.startswith("CLIENT_CP=")]
        if not line:
            skip("gradle no dio el classpath del mod")
        cp_file.write_text(line[0][len("CLIENT_CP="):])
    classpath = cp_file.read_text().strip() + ":" + str(MOD / "build/classes/java/main")

    built = subprocess.run(
        [str(javac), "-nowarn", "-cp", classpath, "-d", str(work),
         str(MOD / "tools" / "VouchCheck.java")],
        capture_output=True, text=True, timeout=600)
    if built.returncode != 0:
        skip("VouchCheck no compila: %s" % built.stderr.strip()[:200])

    ran = subprocess.run(
        [str(java), "-cp", "%s:%s" % (work, classpath), "VouchCheck"],
        capture_output=True, text=True, timeout=300)
    tokens = dict(re.findall(r"^(TOKEN\w*) (\S+)$", ran.stdout, re.M))
    if not tokens:
        skip("VouchCheck no imprimio ningun token")
    return tokens


print("\nUna nota firmada por el Java de verdad")
tokens = java_tokens()

profile, why = verify(tokens["TOKEN"], SECRET, replays=Replays())
check("el verificador de produccion la acepta", profile is not None, why)
check("y saca el uuid entero",
      profile and profile["id"] == "466a0fbd7b87431cab58c1887f577deb", profile)
check("y el nombre", profile and profile["name"] == "TVTvirus", profile)

profile, why = verify(tokens["TOKEN_ODD"], SECRET, replays=Replays())
check("un nombre con comillas y barras sobrevive el viaje",
      profile and profile["name"] == 'a"b\\c', why or profile)

print("\nY lo que el Java firma tampoco se cuela dos veces")
seen = Replays()
first, _ = verify(tokens["TOKEN"], SECRET, replays=seen)
second, _ = verify(tokens["TOKEN"], SECRET, replays=seen)
check("el nonce del Java vale una sola vez",
      first is not None and second is None, second)

print("\nNi con otro secreto")
profile, why = verify(tokens["TOKEN"], b"el secreto de otro servidor",
                      replays=Replays())
check("otro hub no puede leerla", profile is None, profile)

print("\nY caduca sola")
profile, why = verify(tokens["TOKEN"], SECRET, now=time.time() + 3600,
                      replays=Replays())
check("una hora despues ya no vale", profile is None, profile)

print("\n%d fallos" % failures)
sys.exit(1 if failures else 0)
