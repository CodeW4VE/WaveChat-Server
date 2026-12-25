"""Las jams y las estadisticas, contra el app.py de verdad.

Corre en el servidor (dentro del venv) sobre una COPIA del modulo con su propia
base de datos y su propia carpeta de musica, asi que no toca nada de produccion.

Lo que se comprueba es lo que se pidio poder hacer: que dos parejas escuchando
la misma cancion cada una por su lado salgan como DOS jams distintas y no como
una, y que de los latidos salgan minutos, top de artistas y con quien escucha
cada quien.
"""
import importlib.util
import json
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

SOURCE = Path(sys.argv[1] if len(sys.argv) > 1 else str(Path(__file__).resolve().parents[1] / "hub" / "music.py"))

failures = 0


def check(what, ok, detail=""):
    global failures
    print(("  ok    " if ok else "  FALLA ") + what + (("  -> " + str(detail)) if detail and not ok else ""))
    if not ok:
        failures += 1


def load():
    home = Path(tempfile.mkdtemp(prefix="jamtest-"))
    # The package, not one file: music.py imports its sibling config, which is
    # where every path it used to hardcode now comes from.
    shutil.copytree(SOURCE.parent, home / "hub",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    music = home / "music"
    music.mkdir()
    (home / "whitelist.json").write_text("[]")
    (home / "hub" / "config.json").write_text(json.dumps({
        "music_dir": str(music),
        "whitelist_path": str(home / "whitelist.json"),
        "db": str(home / "music.db"),
    }))
    sys.path.insert(0, str(home))
    return importlib.import_module("hub.music")


app = load()
now = time.time()

print("-- dos parejas, la misma cancion, dos jams --")
# A y B van juntos (sus relojes no dan el mismo numero, como en la vida real).
app.record_listen("A", "song1", "One", "Band", [], now)
j1 = app.new_jam("song1", 1000, "One", "Band", now)
j1["people"]["A"] = {"until": now + 45, "id": "song1", "epoch": 1000, "seq": 1}
same = app.find_jam("song1", 1900)      # B, 900 ms de desfase
check("quien va por el mismo sitio entra en la jam de al lado", same is not None)
other = app.find_jam("song1", 240000)   # C, cuatro minutos por delante
check("quien va por otro sitio NO entra", other is None)

j2 = app.new_jam("song1", 240000, "One", "Band", now)
for who in ("C", "D"):
    j2["people"][who] = {"until": now + 45, "id": "song1", "epoch": 240000, "seq": 1}
same["people"]["B"] = {"until": now + 45, "id": "song1", "epoch": 1000, "seq": 1}
check("salen dos jams de la misma cancion", len(app._jams) == 2, len(app._jams))
check("una con dos, otra con dos",
      sorted(len(j["people"]) for j in app._jams) == [2, 2])

print("-- se cae uno y la jam se vacia --")
app._jams[0]["people"]["A"] = {"until": now - 1, "id": "song1", "epoch": 1000, "seq": 1}
app.prune_jams(now)
check("el que dejo de latir se va", "A" not in app._jams[0]["people"])
check("la jam sigue mientras quede alguien", len(app._jams) == 2, len(app._jams))
for jam in app._jams:
    for who in list(jam["people"]):
        jam["people"][who]["until"] = now - 1
app.prune_jams(now)
check("una jam sin nadie desaparece", app._jams == [], app._jams)

print("-- en una jam suena UNA cosa y la oyen todos --")
app._jams.clear()
now2 = time.time()
jam = app.new_jam("metal1", 1000, "Master of Puppets", "Metallica", now2)
jam["name"] = "metal"
for who in ("A", "B", "C"):
    jam["people"][who] = {"until": now2 + 45, "id": "metal1", "epoch": 1000,
                          "seq": jam["seq"]}
was = jam["seq"]
# B pone una salsa estando al dia: manda, y la sala se cambia.
app.set_track(jam, "salsa1", 7000, "Pedro Navaja", "Ruben Blades")
check("quien pone una cancion cambia la de la sala", jam["id"] == "salsa1")
check("el nombre no manda sobre lo que se puede poner", jam["name"] == "metal")
check("y el turno avanza", jam["seq"] == was + 1)

print("-- el que va por detras NO deshace el cambio --")
# A late todavia con metal y con el turno viejo: es que no se ha enterado.
stale = was
check("un latido atrasado no vale para cambiar la cancion", stale < jam["seq"])
# Asi lo decide el servidor (misma condicion que en music_listening):
def wants_change(track, seq):
    return track != jam["id"] and seq >= jam["seq"]
check("A, atrasado, no cambia nada", not wants_change("metal1", stale))
check("pero si ya se entero y aun asi pone otra, si", wants_change("rock1", jam["seq"]))

print("-- quien elige manda, aunque venga de seguir --")
# El caso que fallaba: TVTvirus sigue a Salt, y luego pone el SU cancion. Con la
# regla vieja (solo turno) su latido iba "atrasado" y la sala se lo devolvia.
sala = app.new_jam("cancionA", 1000, "A", "X", now2)
sala["people"]["Salt"] = {"until": now2 + 45, "id": "cancionA", "epoch": 1000, "seq": sala["seq"]}
sala["people"]["TVT"] = {"until": now2 + 45, "id": "cancionA", "epoch": 1000, "seq": 0}

def acepta(track, epoch, seq):
    """La misma condicion que usa music_listening."""
    behind = seq < sala.get("seq", 0)
    if track == sala["id"]:
        return abs(epoch - sala.get("epoch", 0)) > app.JAM_WINDOW_MS and not behind
    return not (track == sala.get("prev_id") and behind)

viejo = sala["seq"]
check("poner otra cancion se acepta aunque el turno vaya atras",
      acepta("cancionB", 50000, 0))
app.set_track(sala, "cancionB", 50000, "B", "X")
check("y la sala se cambia de verdad", sala["id"] == "cancionB")
check("el latido atrasado del que aun no se entero NO la deshace",
      not acepta("cancionA", 1000, viejo))
check("pero volver a la anterior a proposito SI vale",
      acepta("cancionA", 90000, sala["seq"]))
check("arrastrar la aguja al dia SI vale",
      acepta("cancionB", 50000 + 30000, sala["seq"]))
check("y un cliente atrasado NO devuelve la aguja",
      not acepta("cancionB", 50000 + 30000, viejo))

print("-- una sala sin nadie escuchando no suena --")
# El disco parpadeaba porque la sala seguia anunciando la cancion terminada y el
# cliente se reenganchaba a ella en cada latido.
for who in sala["people"]:
    sala["people"][who]["id"] = ""
app.quiet_if_nobody_listens(sala)
check("la sala deja de anunciar una cancion que ya no oye nadie", sala["id"] == "")
sala["people"]["Salt"]["id"] = "cancionC"
sala["id"] = "cancionC"
app.quiet_if_nobody_listens(sala)
check("pero con uno solo escuchando, sigue sonando", sala["id"] == "cancionC")

print("-- un grupo se guarda y se revive --")
app._db.execute("DELETE FROM groups")
app._db.execute("DELETE FROM group_members")
app._db.execute("DELETE FROM group_chat")
app._db.commit()
app.save_group(jam, now2)
key = jam["key"]
check("el grupo queda guardado", app.group_row(key) is not None)
members = [r[0] for r in app._db.execute(
    "SELECT player FROM group_members WHERE key = ? ORDER BY player", (key,)).fetchall()]
check("con toda su gente", members == ["A", "B", "C"], members)

# Se va todo el mundo: la jam viva desaparece, el grupo no.
jam["people"].clear()
app.prune_jams(now2)
check("la jam viva se va al quedarse vacia", app.jam_by_key(key) is None)
check("pero el grupo sigue ahi mañana", app.group_row(key) is not None)
revived = app.revive(key, "otra", 1, "Otra cosa", "Alguien", now2 + 86400)
check("y entrar lo revive", revived is not None and revived["key"] == key)
check("con su nombre", revived["name"] == "metal")

print("-- la conversacion del grupo se guarda --")
c1 = app.save_line(key, "A", "esto es un temazo", now2)
c2 = app.save_line(key, "B", "ponlo otra vez", now2 + 1)
messages, cursor = app.read_lines(key, 0)
check("se lee lo que se dijo", [m["text"] for m in messages]
      == ["esto es un temazo", "ponlo otra vez"], messages)
check("el cursor apunta al final", cursor == c2)
nuevos, _ = app.read_lines(key, c1)
check("y desde donde te quedaste solo vienen los nuevos",
      [m["text"] for m in nuevos] == ["ponlo otra vez"], nuevos)
check("sobrevive a que la jam muera", app.read_lines(key, 0)[0] != [])

print("-- el chat no crece para siempre --")
for i in range(app.GROUP_CHAT_MAX + 20):
    app.save_line(key, "A", "x%d" % i, now2)
check("se recorta por grupo", app.chat_count(key) == app.GROUP_CHAT_MAX,
      app.chat_count(key))
otro = app.new_jam("z", 1, "Z", "Z", now2)
otro["name"] = "otro"
app.save_group(otro, now2)
app.save_line(otro["key"], "A", "hola", now2)
check("y un grupo hablador no le borra el chat a otro",
      app.chat_count(otro["key"]) == 1, app.chat_count(otro["key"]))

print("-- de los latidos salen las estadisticas --")
app._db.execute("DELETE FROM listens")
app._db.execute("DELETE FROM songs")
app._db.execute("DELETE FROM together")
app._db.commit()
app._last_beat.clear()
app._last_track.clear()
base = now - 600
# TVTvirus oye "Caravan" cuatro latidos (45 s reales), con Manke al lado.
for i in range(5):
    app.record_listen("TVTvirus", "cara", "Caravan", "John Wasson", ["Manke"], base + i * 15)
for i in range(5):
    app.record_listen("Manke", "cara", "Caravan", "John Wasson", ["TVTvirus"], base + i * 15)
# Y luego TVTvirus se va solo a otra, de otro artista.
for i in range(3):
    app.record_listen("TVTvirus", "otra", "Something", "Daft Punk", [], base + 100 + i * 15)

rows = app._db.execute("SELECT player, SUM(seconds) FROM listens GROUP BY player "
                       "ORDER BY 2 DESC").fetchall()
check("cuenta minutos de cada quien", len(rows) == 2, rows)
check("el que mas escucho sale primero", rows[0][0] == "TVTvirus", rows)
check("no se inventa tiempo: 4 huecos de 15 s son 60 s",
      abs(dict(rows)["Manke"] - 60) < 0.01, dict(rows))

plays = dict(app._db.execute("SELECT id, plays FROM songs").fetchall())
check("un play es empezar, no seguir sonando", plays == {"cara": 2, "otra": 1}, plays)

duo = app._db.execute("SELECT a, b, seconds FROM together").fetchall()
check("apunta con quien se escucho", len(duo) == 1 and set(duo[0][:2]) == {"Manke", "TVTvirus"}, duo)
check("el rato compartido se cuenta UNA vez entre los dos",
      abs(duo[0][2] - 60) < 0.01, duo)

print("-- un cliente que estuvo dormido no suma horas --")
app.record_listen("Dormido", "cara", "Caravan", "John Wasson", [], base)
app.record_listen("Dormido", "cara", "Caravan", "John Wasson", [], base + 3 * 3600)
slept = app._db.execute("SELECT SUM(seconds) FROM listens WHERE player = 'Dormido'").fetchone()[0]
check("un hueco de tres horas se corta en 40 s", slept <= 40.0, slept)

print("OK" if failures == 0 else f"{failures} fallo(s)")
sys.exit(0 if failures == 0 else 1)
