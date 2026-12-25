"""A music group's list and its chat belong to its members.

Found on 22-oct: /music/groups?name= answered anybody with anybody's groups,
keys included, and with a key /music/jam/chat read the conversation. What is
checked: both need the short music token, the list is only the asker's own
groups whatever name is sent, and the chat only opens for a member.
"""
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
DATA = tempfile.mkdtemp(prefix="music-groups-")
os.environ["W4VE_DATA_DIR"] = DATA
sys.path.insert(0, str(ROOT))
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from hub import music  # noqa: E402


class PrivateGroups(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app = FastAPI()
        app.include_router(music.app)
        cls.http = TestClient(app)
        now = time.time()
        cls.key = "a1b2c3d4e5f60718"
        music.save_group({"key": cls.key, "name": "metal", "people": {"Alice", "Bob"}}, now)
        music.join_group(cls.key, "Alice", now)
        music.join_group(cls.key, "Bob", now)
        music.save_line(cls.key, "Alice", "secret plans", now)
        music._tokens["t-alice"] = ("Alice", now + 60)
        music._tokens["t-eve"] = ("Eve", now + 60)
        music._tokens["t-old"] = ("Alice", now - 1)

    def get(self, path, token=None):
        headers = {"X-WaveChat-Token": token} if token else {}
        return self.http.get(path, headers=headers)

    def test_no_token_no_list_and_no_chat(self):
        self.assertEqual(self.get("/music/groups?name=Alice").status_code, 401)
        self.assertEqual(self.get("/music/jam/chat?room=" + self.key).status_code, 401)
        self.assertEqual(self.get("/music/groups", "t-old").status_code, 401)

    def test_the_list_is_your_own_whatever_name_is_asked(self):
        mine = self.get("/music/groups", "t-alice").json()["groups"]
        self.assertEqual([group["key"] for group in mine], [self.key])
        snooping = self.get("/music/groups?name=Alice", "t-eve").json()["groups"]
        self.assertEqual(snooping, [])

    def test_the_chat_opens_for_members_only(self):
        reply = self.get("/music/jam/chat?room=" + self.key, "t-alice")
        self.assertEqual(reply.status_code, 200)
        self.assertEqual([line["text"] for line in reply.json()["messages"]], ["secret plans"])
        self.assertEqual(self.get("/music/jam/chat?room=" + self.key, "t-eve").status_code, 403)


if __name__ == "__main__":
    unittest.main()
