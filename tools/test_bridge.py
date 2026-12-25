#!/usr/bin/env python3
"""The bridge, tested where it can be tested: everything except Discord itself.

Two halves. The reading half is regexes over console lines, and it is checked
against the lines a real server prints, including the ones that must **not** be
mistaken for chat. The talking half is a real Unix socket conversation with a
real guardian, which is what proves the hub can reach the game without RCON,
without a password of its own and without a mod on the server.

Logging into Discord needs a token and is the one part left over.

    tools/test_bridge.py
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
W4VE = Path(os.environ.get("W4VE_SOURCE", ROOT.parent / "w4ve"))

sys.path.insert(0, str(ROOT))
os.environ.setdefault("W4VE_DATA_DIR", tempfile.mkdtemp(prefix="bridge-data-"))
os.environ.setdefault("W4VE_REQUIRE_WHITELIST", "false")

from hub import bridge  # noqa: E402
from hub import guardian as guardian_mod  # noqa: E402

failures = 0


def check(what, ok, detail=""):
    global failures
    print(("  ok    " if ok else "  FALLA ") + what
          + (("  -> " + str(detail)) if detail and not ok else ""))
    if not ok:
        failures += 1


print("-- reading the console --")
chat = bridge.parse_chat("[12:00:00] [Server thread/INFO]: <TVTvirus> hello there")
check("a chat line is read", chat == ("TVTvirus", "hello there"), chat)
check("with the brackets of a modded server too",
      bridge.parse_chat("[Server thread/INFO] [minecraft/MinecraftServer]: "
                        "<Hugo> hi") == ("Hugo", "hi"))
check("a message with < in it survives",
      bridge.parse_chat("[Server thread/INFO]: <kades> 3 < 4")
      == ("kades", "3 < 4"))

print("-- what must NOT be taken for somebody talking --")
for line in ["[Server thread/INFO]: Done (12.345s)! For help, type \"help\"",
             "[Server thread/INFO]: [Rcon] <TVTvirus> fake",
             "[Server thread/WARN]: Can't keep up! Is the server overloaded?",
             "[Server thread/INFO]: TVTvirus issued server command: /gamemode creative"]:
    check("not chat: " + line[-40:], bridge.parse_chat(line) is None)

print("-- joins, leaves and deaths --")
joined = bridge.parse_event("[Server thread/INFO]: Hugo joined the game")
check("a join is seen", joined and joined[0] == "joined" and joined[1] == "Hugo", joined)
left = bridge.parse_event("[Server thread/INFO]: Hugo left the game")
check("a leave is seen", left and left[0] == "left")
death = bridge.parse_event("[Server thread/INFO]: TVTvirus was slain by a Zombie")
check("a death keeps Minecraft's own wording",
      death and death[0] == "death" and death[2] == "TVTvirus was slain by a Zombie",
      death)

print("-- talking to a real guardian --")
home = Path(tempfile.mkdtemp(prefix="bridge-"))
(home / "server").mkdir()
(home / "w4ve.toml").write_text(
    '[server]\nkind = "server"\nmc = "1.21"\ngame_dir = "server"\n'
    'start = "python3 fake.py"\n\n[pieces]\n')
# A server that is not Minecraft but behaves like one where it matters: it
# prints to stdout and it reads its stdin.
(home / "server" / "fake.py").write_text(
    "import sys\n"
    "print('[Server thread/INFO]: Done (0.1s)! For help, type \"help\"', flush=True)\n"
    "for line in sys.stdin:\n"
    "    print('[Server thread/INFO]: got ' + line.strip(), flush=True)\n")

runner = subprocess.Popen(
    [sys.executable, str(W4VE / "w4ve.py"), "--dir", str(home), "run", "--quiet"],
    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
try:
    seen = []
    link = guardian_mod.Guardian(root=home, on_line=lambda who, line: seen.append(line))
    for _ in range(50):
        if guardian_mod.socket_path(home) is not None:
            break
        time.sleep(0.2)
    check("the guardian's socket is found",
          guardian_mod.socket_path(home) is not None)
    link.start()
    time.sleep(1.5)
    check("and we are listening to it", link.connected)

    # The bridge writing into the game: the fake server echoes what it reads.
    sent = link.say("SomeoneOnDiscord", "hello from the other side")
    check("a message can be written into the console", sent)
    time.sleep(1.0)
    echoed = " ".join(seen)
    check("the server received a tellraw", "tellraw @a" in echoed, echoed[-160:])
    check("the text went as data, not glued into the command",
          '"hello from the other side"' in echoed, echoed[-200:])

    # And a quote in a message cannot become part of the command.
    link.say("Someone", 'he said "hi" \\ then left')
    time.sleep(0.8)
    everything = " ".join(seen)
    check("a message full of quotes is still one command",
          everything.count("tellraw @a") == 2, everything[-200:])

    link.stop()
finally:
    runner.terminate()
    try:
        runner.wait(timeout=15)
    except subprocess.TimeoutExpired:
        runner.kill()

print()
print("OK" if not failures else "%d FALLAN" % failures)
sys.exit(1 if failures else 0)
