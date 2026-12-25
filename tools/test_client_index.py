"""The client index the hub serves is the one the mod and `w4ve join` read.

Found on 22-oct: W4VE writes {"minecraft": {mc: {"file", ...}}} beside the
jars, while the mod and `w4ve join` read {mc: {"url", ...}} with an https
address; served as it was, neither could have used it. What is checked: the
hub rewrites it with its own address, and serves only the jars it lists.
"""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
HOME = Path(tempfile.mkdtemp(prefix="client-index-"))
os.environ["W4VE_SERVER_ROOT"] = str(HOME)
os.environ.setdefault("W4VE_DATA_DIR", str(HOME / "data"))
os.environ["W4VE_PUBLIC_URL"] = "https://chat.example.net"
sys.path.insert(0, str(ROOT))
from fastapi.testclient import TestClient  # noqa: E402
from hub import main  # noqa: E402

RECORD = {"piece": "wavechat-server", "version": "1.1.0", "minecraft": {
    "1.21": {"version": "4.9.5", "file": "wavechat-4.9.5+1.21.jar", "sha256": "ab" * 32},
    "1.21.4": {"version": "4.9.5", "file": "../escape.jar", "sha256": "cd" * 32},
}}


class ClientIndex(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = HOME / "w4ve" / "client"
        folder.mkdir(parents=True)
        (folder / "latest.json").write_text(json.dumps(RECORD))
        (folder / "wavechat-4.9.5+1.21.jar").write_bytes(b"jar")
        (folder / "notes.txt").write_text("not for you")
        cls.http = TestClient(main.app)

    def test_the_index_is_in_the_mods_own_form(self):
        index = self.http.get("/dl/latest.json").json()
        self.assertEqual(index, {"1.21": {"version": "4.9.5", "sha256": "ab" * 32,
                                          "url": "https://chat.example.net/dl/wavechat-4.9.5+1.21.jar"}})

    def test_only_listed_jars_are_served(self):
        self.assertEqual(self.http.get("/dl/wavechat-4.9.5+1.21.jar").content, b"jar")
        self.assertEqual(self.http.get("/dl/notes.txt").status_code, 404)


if __name__ == "__main__":
    unittest.main()
