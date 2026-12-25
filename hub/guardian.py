"""Talking to the W4VE guardian, which already owns the Minecraft server.

The bridge needs two things from the game: to read what people say, and to say
something back. Both already exist a few centimetres away: the guardian reads
the console line by line and can write into it. So instead of a second RCON
connection with a password of its own, or a companion mod, the hub asks the
process that is already there.

The protocol is JSON, one object per line, over a Unix socket:

    {"cmd": "tail"}                 -> every console line from now on
    {"cmd": "send", "text": "..."}  -> written into the server's console

⚠️ The socket is not always where you would expect. A Unix socket path cannot
be longer than about 108 characters, and a real server folder nested inside a
Pterodactyl volume goes past that, so the guardian falls back to /tmp and
leaves the real location in `w4ve/run/control.sock.path`. Reading that file is
not an edge case, it is the normal case on the machine this was written for.
"""

import json
import os
import socket
import threading
import time
from pathlib import Path

from . import config

RECONNECT_SECONDS = 5


def socket_path(root=None):
    """Where the guardian is listening, or None if it is not running."""
    base = Path(root or config.ROOT) / "w4ve" / "run"
    pointer = base / "control.sock.path"
    if pointer.exists():
        try:
            written = pointer.read_text(encoding="utf-8").strip()
            if written:
                return Path(written)
        except OSError:
            pass
    direct = base / "control.sock"
    return direct if direct.exists() else None


class Guardian:
    """A connection to the guardian that comes back by itself.

    Coming back matters more than it looks: the guardian is restarted to update
    it, and a bridge that gave up the first time would then need somebody to
    notice and restart it too. That is exactly the kind of thing nobody
    notices for three days.
    """

    def __init__(self, root=None, on_line=None):
        self.root = root
        self.on_line = on_line
        self._socket = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self.connected = False

    # ------------------------------------------------------------- lifetime

    def start(self):
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="wavechat-guardian")
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._close()

    def _run(self):
        while not self._stop.is_set():
            path = socket_path(self.root)
            if path is None:
                # No guardian here: not an error. Somebody can be running the
                # hub next to a server started some other way.
                self._stop.wait(RECONNECT_SECONDS)
                continue
            try:
                self._listen(path)
            except OSError:
                pass
            self.connected = False
            self._stop.wait(RECONNECT_SECONDS)

    def _listen(self, path):
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.settimeout(10)
        connection.connect(str(path))
        connection.settimeout(None)
        with self._lock:
            self._socket = connection
        connection.sendall(b'{"cmd": "tail"}\n')
        self.connected = True
        buffer = b""
        while not self._stop.is_set():
            chunk = connection.recv(8192)
            if not chunk:
                break
            buffer += chunk
            while b"\n" in buffer:
                raw, buffer = buffer.split(b"\n", 1)
                self._line(raw)
        self._close()

    def _line(self, raw):
        if not raw.strip():
            return
        try:
            message = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            return
        # The tail sends console lines; replies to commands come the same way,
        # and are not lines from the game.
        text = message.get("line")
        if text and self.on_line:
            try:
                self.on_line(message.get("process", "server"), text)
            except Exception:
                # A bridge that throws inside the reader kills the reader, and
                # then nothing is bridged and nothing says why.
                pass

    def _close(self):
        with self._lock:
            if self._socket is not None:
                try:
                    self._socket.close()
                except OSError:
                    pass
                self._socket = None
        self.connected = False

    # -------------------------------------------------------------- sending

    def send(self, text):
        """Write one line into the server's console. True if it went out.

        A separate connection each time, on purpose: the tailing one is
        readable-only from our side, and mixing a request into it would race
        with the stream of lines coming back.
        """
        path = socket_path(self.root)
        if path is None:
            return False
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(10)
                connection.connect(str(path))
                connection.sendall(
                    (json.dumps({"cmd": "send", "text": text}) + "\n").encode())
                answer = connection.recv(65536)
            return b'"ok": true' in answer or b'"ok":true' in answer
        except OSError:
            return False

    def say(self, name, message):
        """Put a chat message in front of everybody, with the name in front.

        `tellraw` rather than `say`, because `say` italicises everything and
        wraps it in stars: fine for an announcement, wrong for somebody
        talking. The text is passed as data, never concatenated into the
        command, so a message full of quotes cannot become a command.
        """
        payload = [
            {"text": "[", "color": "dark_gray"},
            {"text": "D", "color": "blue"},
            {"text": "] ", "color": "dark_gray"},
            {"text": str(name), "color": "aqua"},
            {"text": ": ", "color": "gray"},
            {"text": str(message), "color": "white"},
        ]
        return self.send("tellraw @a " + json.dumps(payload))
