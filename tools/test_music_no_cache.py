"""Jams without keeping songs: the default for a new hub (9-dic, WaveChat 5.0).

Music used to be one switch, and turning it on meant a cache in gigabytes and a
yt-dlp on the server. Now jams are on by default and each player fetches the
song themselves; the cache is a second switch. What is checked, in separate
processes because config is read at import: the default hub runs jams and says
`music_no_cache`, refuses the song-keeping endpoints, still ends a song on time
from the length the host sent; an explicit `music` yes keeps the old cache.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

PROBE = r'''
import json, sys, time
sys.path.insert(0, sys.argv[1])
from fastapi import FastAPI
from fastapi.testclient import TestClient
from hub import config, music
app = FastAPI(); app.include_router(music.app, prefix="/v1")
http = TestClient(app)
music._tokens["t"] = ("Alice", time.time() + 60)
out = {"caps": config.capabilities(), "cache": config.MUSIC_CACHE,
       "resolve": http.post("/v1/music/resolve", data={"url": "x"}).status_code,
       "find": http.get("/v1/music/find?q=x").status_code,
       "upload": http.post("/v1/music/upload", data={"id": "x"}).status_code,
       "want": http.post("/v1/music/want", data={"token": "t", "id": "x"}).status_code}
beat = http.post("/v1/music/listening", data={"token": "t", "id": "abc123", "epoch": int(time.time()*1000) - 30000,
                 "title": "Song", "seconds": 20, "canfetch": 1, "room": ""})
out["beat"] = beat.status_code
out["fetch_job"] = "fetch" in beat.json()
jam = next((j for j in music._jams if "Alice" in j["people"]), None)
out["seconds"] = jam and jam.get("seconds")
if jam:
    music.quiet_if_finished(jam, time.time())
    out["ended"] = jam["id"] == ""
print(json.dumps(out))
'''


def probe(env):
    data = tempfile.mkdtemp(prefix="music-no-cache-")
    full = {k: v for k, v in os.environ.items() if not k.startswith("W4VE_")}
    full.update({"W4VE_DATA_DIR": data, "W4VE_REQUIRE_WHITELIST": "false"}, **env)
    done = subprocess.run([sys.executable, "-c", PROBE, str(ROOT)], env=full,
                          capture_output=True, text=True, timeout=120)
    if done.returncode != 0:
        raise AssertionError(done.stderr[-2000:])
    return json.loads(done.stdout.strip().splitlines()[-1])


class NoCache(unittest.TestCase):
    def test_new_hub_runs_jams_without_keeping_songs(self):
        out = probe({})
        self.assertTrue(out["caps"]["music"])
        self.assertTrue(out["caps"]["music_no_cache"])
        self.assertFalse(out["cache"])
        for name in ("resolve", "find", "upload", "want"):
            self.assertEqual(out[name], 404, name)
        self.assertEqual(out["beat"], 200)
        self.assertFalse(out["fetch_job"], "nobody is asked to fetch for a cache that does not exist")
        self.assertEqual(out["seconds"], 20)
        self.assertTrue(out["ended"], "a 20 s song started 30 s ago has ended, without a file to measure")

    def test_music_said_yes_keeps_the_cache(self):
        out = probe({"W4VE_MUSIC": "true"})
        self.assertTrue(out["cache"])
        self.assertFalse(out["caps"]["music_no_cache"])
        self.assertNotEqual(out["find"], 404)

    def test_cache_can_be_asked_for_or_refused(self):
        self.assertTrue(probe({"W4VE_MUSIC_CACHE": "true"})["cache"])
        self.assertFalse(probe({"W4VE_MUSIC": "true", "W4VE_MUSIC_CACHE": "false"})["cache"])

    def test_music_off_is_off(self):
        out = probe({"W4VE_MUSIC": "false"})
        self.assertFalse(out["caps"]["music"])
        self.assertFalse(out["caps"]["music_no_cache"])


if __name__ == "__main__":
    unittest.main()
