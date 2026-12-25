"""The admin's "Only whitelisted players" answer is what decides uploads (4-nov).

Real test: require_whitelist = false, empty whitelist.json, and every picture
from the game came back 403 "no estas en la whitelist".
"""
import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("W4VE_DATA_DIR", tempfile.mkdtemp(prefix="wl-"))

from hub import config, upload  # noqa: E402


class Mojang:
    status_code = 200
    content = b'{"id": "466a0fbd7b87431cab58c1887f577deb", "name": "TVTvirus"}'

    def json(self):
        return {"id": "466a0fbd7b87431cab58c1887f577deb", "name": "TVTvirus"}


class Client:
    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, *a, **k):
        return Mojang()


class WhitelistSetting(unittest.TestCase):
    def check(self, required):
        with tempfile.TemporaryDirectory() as folder:
            empty = Path(folder) / "whitelist.json"
            empty.write_text("[]")
            with mock.patch.object(upload.httpx, "AsyncClient", Client), \
                    mock.patch.object(config, "REQUIRE_WHITELIST", required), \
                    mock.patch.object(upload, "WHITELIST", empty, create=True):
                return asyncio.run(upload.verified_player("TVTvirus", "abc"))

    def test_off_lets_a_verified_player_upload(self):
        profile, refused = self.check(False)
        self.assertIsNone(refused)
        self.assertEqual(profile["name"], "TVTvirus")

    def test_on_still_refuses_somebody_not_on_it(self):
        profile, refused = self.check(True)
        self.assertIsNone(profile)
        self.assertEqual(refused.status_code, 403)


if __name__ == "__main__":
    unittest.main()
