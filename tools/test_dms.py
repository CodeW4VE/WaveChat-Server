#!/usr/bin/env python3
"""Contrato del historial privado por UUID, sin levantar FastAPI."""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hub"))
from dm_store import DmStore


def main():
    hugo = "11111111-1111-1111-1111-111111111111"
    virus = "22222222222222222222222222222222"
    with tempfile.TemporaryDirectory() as tmp:
        store = DmStore(Path(tmp) / "dms.sqlite3")
        store.touch_profile(hugo, "Hugolol89")
        first = store.send(hugo, "Hugolol89", virus, "TVTvirus", " hola   mae ")
        assert first["body"] == "hola mae"
        assert store.sync(virus)[0]["sender_name"] == "Hugolol89"
        assert store.sync(hugo, first["id"]) == []

        for number in range(505):
            store.send(virus, "TVTvirus", hugo, "Hugolol89", "m{}".format(number))
        history = store.sync(hugo, 0)
        assert len(history) == 500
        assert history[-1]["body"] == "m504"

        # Amistades: la presencia no se filtra antes de aceptar y caduca sola.
        assert store.friend_request(hugo, virus, "TVTvirus") == "pending"
        hugo_social = store.social(hugo, now_ms=1_000_000)
        virus_social = store.social(virus, now_ms=1_000_000)
        assert hugo_social["outgoing"][0]["uuid"] == virus
        assert virus_social["incoming"][0]["uuid"] == hugo.replace("-", "")
        assert hugo_social["friends"] == []
        store.touch_presence(virus, "TVTvirus", "MineWave SMP", "smp.minewave.net",
                             now_ms=1_000_000)
        assert store.social(hugo, now_ms=1_000_001)["friends"] == []
        store.friend_accept(virus, hugo)
        friend = store.social(hugo, now_ms=1_000_001)["friends"][0]
        assert friend["online"] is True
        assert friend["serverName"] == "MineWave SMP"
        assert friend["serverAddress"] == "smp.minewave.net"
        friend = store.social(hugo, now_ms=1_100_000)["friends"][0]
        assert friend["online"] is False and friend["serverAddress"] == ""
        store.friend_remove(hugo, virus)
        assert store.social(hugo, now_ms=1_100_000)["friends"] == []

        # Cada consulta cierra su base: el hub del banco se quedo sin archivos
        # (tope 1024) en diez minutos de sondeo de DMs (21-dic).
        def open_dbs():
            fds = Path("/proc/self/fd")
            if not fds.is_dir():
                return 0
            count = 0
            for fd in fds.iterdir():
                try:
                    if "dms.sqlite3" in str(fd.readlink()):
                        count += 1
                except OSError:
                    pass
            return count
        for _ in range(300):
            store.sync(hugo, 0)
            store.social(hugo, now_ms=1_100_000)
        assert open_dbs() <= 2, "la base de DMs queda abierta: {} descriptores".format(open_dbs())

    print("OK: DMs, amistades privadas, presencia con caducidad e historial de 500")


if __name__ == "__main__":
    main()
