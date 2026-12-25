"""El relevo: quien no puede bajar deja el recado y otro lo recoge."""
import importlib.util, json, os, pathlib, shutil, sys, tempfile, time
HUB = pathlib.Path(__file__).resolve().parents[1] / "hub"
home = tempfile.mkdtemp(prefix="relay-")
# The whole package is copied, not one file: `music.py` imports its sibling
# `config`, which is what stopped it being a lump of absolute paths.
shutil.copytree(HUB, home + "/hub",
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
os.makedirs(home + "/music", exist_ok=True)
open(home + "/whitelist.json", "w").write("[]")
json.dump({"music_dir": home + "/music", "whitelist_path": home + "/whitelist.json",
           "db": home + "/m.db"}, open(home + "/hub/config.json", "w"))
sys.path.insert(0, home)
import importlib
app = importlib.import_module("hub.music")


fails = 0
def check(what, ok, detail=""):
    global fails
    print(("  ok    " if ok else "  FALLA ") + what + (("  -> " + str(detail)) if not ok and detail else ""))
    if not ok: fails += 1

now = time.time()
app._wanted["abc123"] = {"by": "Salt", "query": "una cancion", "title": "Una",
                         "at": now, "given": ""}
check("a quien lo pidio NO se le encarga", app.job_for("Salt", now) is None)
job = app.job_for("TVTvirus", now)
check("a otro si", job is not None and job["id"] == "abc123", job)
check("y con lo que hay que buscar", job and job["query"] == "una cancion")
check("no se le encarga a dos a la vez", app.job_for("Otro", now + 1) is None)
check("pero al mismo se le puede recordar", app.job_for("TVTvirus", now + 2) is not None)
# Cuando aparece el archivo, el recado se olvida solo.
open(home + "/music/abc123.ogg", "wb").write(b"OggS")
check("una vez esta, ya no se le pide a nadie",
      app.job_for("TVTvirus", now + 200) is None)
check("y el recado desaparece", "abc123" not in app._wanted)
print()
print("-- una sala no se cae debajo de quien esta dentro --")
# Lo que veia Salt: se quedaba sin nada sonando, la jam se podaba, y su cliente
# pedia una sala que ya no existia. El servidor le contestaba con otra o con
# ninguna, y desde fuera parecia que la jam le expulsaba.
app._jams.clear()
sala = app.new_jam("x", 1, "X", "Y", now)
llave = sala["key"]
sala["people"].clear()
app.prune_jams(now)
check("una jam vacia se poda, como debe", app.jam_by_key(llave) is None)
vuelta = app.revive(llave, "", 0, "", "", now)
check("pero quien sigue nombrandola la levanta otra vez", vuelta is not None)
check("y con LA MISMA llave", vuelta["key"] == llave, vuelta["key"])
check("aunque nunca tuviera nombre", vuelta["name"] == "")

app._db.execute("INSERT OR REPLACE INTO groups (key, name, created, active) "
                "VALUES (?, ?, ?, ?)", ("g1", "metal", int(now), int(now)))
app._db.commit()
grupo = app.revive("g1", "", 0, "", "", now)
check("y un grupo guardado vuelve con su nombre", grupo["name"] == "metal", grupo["name"])

shutil.rmtree(home, ignore_errors=True)
print("OK" if fails == 0 else f"{fails} fallo(s)")
sys.exit(0 if fails == 0 else 1)
