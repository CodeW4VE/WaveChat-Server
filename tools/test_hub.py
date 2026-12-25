#!/usr/bin/env python3
"""The hub as one process: what it offers, and what it refuses to pretend.

Run it with an interpreter that has fastapi and httpx:

    tools/test_hub.py
"""
import importlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

failures = 0


def check(what, ok, detail=""):
    global failures
    print(("  ok    " if ok else "  FALLA ") + what
          + (("  -> " + str(detail)) if detail and not ok else ""))
    if not ok:
        failures += 1


def load(**environment):
    """A fresh copy of the hub, with the environment W4VE would hand it."""
    home = Path(tempfile.mkdtemp(prefix="hub-"))
    shutil.copytree(ROOT / "hub", home / "hub",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc",
                                                  "config.json"))
    (home / "server").mkdir()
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


print("-- what a fresh hub offers --")
home, hub = load(W4VE_PUBLIC_URL="https://chat.example.com")
api = client(hub)
hello = api.get("/hello").json()
check("it says what software it is", hello["software"] == "wavechat-hub")
check("uploads and private messages are on",
      hello["capabilities"]["upload"] and hello["capabilities"]["dm"])
# Jams are on by default since 9-dic (e2f9936): listening together costs the
# hub only who plays what; keeping the songs is its own switch, and it is off.
check("jams are on, keeping songs is off unless somebody asked for it",
      hello["capabilities"]["music"] is True and hello["capabilities"]["music_no_cache"] is True)
check("no Discord means no Discord, not a broken bridge",
      hello["capabilities"]["discord"] is False)
check("the upload endpoint answers", api.get("/v1/api/upload/health").status_code == 200)
check("the music endpoint answers",
      api.get("/v1/api/music/health").status_code == 200)
check("no songs are served when the hub does not keep them",
      api.get("/v1/music/anything.opus").status_code == 404)

print("-- community chat on an http address says why it is off, and how out --")
# 20-dic, clean VPS: this was "pairing configuration is invalid or missing",
# and the log a person is told to read said nothing at all.
import contextlib, io
said = io.StringIO()
with contextlib.redirect_stderr(said):
    home, hub = load(W4VE_PUBLIC_URL="http://chat.example.com", W4VE_NATIVE_CHAT="yes")
problems = client(hub).get("/health").json()["problems"]
check("health names the code", any("[HTTPS-NEEDED]" in p for p in problems), problems)
check("and the way out", any("native_chat=no" in p and "https://" in p for p in problems), problems)
check("the startup log says the same", "[HTTPS-NEEDED]" in said.getvalue(), said.getvalue()[-300:])

print("-- health says what is wrong instead of dying --")
home, hub = load()          # no public url on purpose
api = client(hub)
body = api.get("/health").json()
check("it still answers", api.get("/health").status_code == 200)
check("and it says the address is missing",
      any("public address" in line for line in body["problems"]), body["problems"])
check("ok is false while that is true", body["ok"] is False)
check("readiness is 503 when configuration is incomplete", api.get("/ready").status_code == 503)

print("-- the whitelist is found where the operator said, not where we run --")
home, hub = load(W4VE_PUBLIC_URL="https://x.example",
                 W4VE_GAME_DIR="different-game",
                 W4VE_WHITELIST_PATH="server/whitelist.json")
from hub import config as fresh_config          # noqa: E402
check("a relative path means relative to the server",
      Path(fresh_config.WHITELIST).is_absolute()
      and Path(fresh_config.WHITELIST).exists(), fresh_config.WHITELIST)

print("-- automatic whitelist follows the managed Minecraft game folder --")
for layout in (".", "server", "games/technical"):
    home, hub = load(W4VE_PUBLIC_URL="https://x.example", W4VE_GAME_DIR=layout,
                     W4VE_WHITELIST_PATH="auto")
    from hub import config as layout_config
    expected = home / layout / "whitelist.json"
    check("game layout " + layout, layout_config.WHITELIST.resolve() == expected.resolve(), layout_config.WHITELIST)
    if not expected.exists():
        check("missing whitelist keeps access unavailable " + layout, client(hub).get("/ready").status_code == 503)
        expected.parent.mkdir(parents=True, exist_ok=True)
        expected.write_text("[]")
    check("valid whitelist permits readiness " + layout, client(hub).get("/ready").status_code == 200)

print("-- turning something off actually turns it off --")
home, hub = load(W4VE_PUBLIC_URL="https://x.example", W4VE_UPLOADS="false",
                 W4VE_DMS="false")
api = client(hub)
check("no upload route when uploads are off",
      api.get("/v1/api/upload/health").status_code == 404)

print("-- an emote codepoint, once given, is never given away --")
sys.path.insert(0, str(ROOT))
from hub import emotes                          # noqa: E402
existing = [{"name": "a", "codepoint": "U+E000"},
            {"name": "b", "codepoint": "U+E001"}]
check("the next one is the first free slot",
      emotes.next_codepoint(existing) == 0xE002)
existing.append({"name": "c", "codepoint": "U+E005"})
# A hole may be a deleted emote that clients still have cached; giving its
# slot to another one would show the wrong picture.
check("a hole is skipped, never handed to another emote",
      emotes.next_codepoint(existing) == 0xE006)

print()
print("OK" if not failures else "%d FALLAN" % failures)
sys.exit(1 if failures else 0)
