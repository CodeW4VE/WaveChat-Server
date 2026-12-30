"""The server album over HTTP, against the real hub, and the rule that an
action this hub does not know is refused instead of published as a picture."""
import importlib, io, json, os, shutil, sys, tempfile, unittest
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
HUGO, SALT, OP = "0f" * 16, "1a" * 16, "2b" * 16


def png(color, size=(1920, 1080)):
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, format="PNG")
    return out.getvalue()


class Album(unittest.TestCase):
    env = {}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        home = self.home = Path(self.tmp.name)
        shutil.copytree(ROOT / "hub", home / "hub", ignore=shutil.ignore_patterns("__pycache__", "config.json"))
        (home / "server").mkdir()
        (home / "server/whitelist.json").write_text("[]")
        (home / "server/ops.json").write_text(json.dumps([{"uuid": "2b2b2b2b-2b2b-2b2b-2b2b-2b2b2b2b2b2b", "level": 4}]))
        for key in [k for k in os.environ if k.startswith("W4VE_")]:
            del os.environ[key]
        os.environ.update(W4VE_SERVER_ROOT=str(home), W4VE_DATA_DIR=str(home / "data"),
                          W4VE_PUBLIC_URL="https://chat.example.com", **self.env)
        for name in [n for n in sys.modules if n == "hub" or n.startswith("hub.")]:
            del sys.modules[name]
        sys.path.insert(0, str(home))
        self.addCleanup(sys.path.remove, str(home))
        self.main = importlib.import_module("hub.main")
        self.upload = importlib.import_module("hub.upload")
        self.as_("ItsHugo89", HUGO)

        async def verified(*args):
            return dict(self.who), None
        self.upload.verified_player = verified
        self.client = TestClient(self.main.app)

    def tearDown(self):
        self.client.close()
        self.tmp.cleanup()

    def as_(self, name, uuid):
        self.who = {"name": name, "id": uuid}

    def say(self, action, data=None, **form):
        files = {"file": ("shot.png", data, "application/octet-stream")} if data else None
        return self.client.post("/v1/api/upload", files=files,
                                data={"username": "x", "serverId": "y", "action": action, **form})

    def test_add_list_fetch(self):
        body = self.say("album_add", png("#3366aa"), caption="  the   farm\nnew ").json()
        photo = body["photo"]
        self.assertTrue(body["new"])
        self.assertEqual((photo["by"], photo["caption"], photo["width"]), ("ItsHugo89", "the farm new", 1920))
        listed = self.say("album_list", before="0").json()
        self.assertEqual(listed["base"], "https://chat.example.com/v1/album/")
        self.assertEqual([p["id"] for p in listed["photos"]], [photo["id"]])
        self.assertEqual(self.client.get("/v1/album/" + photo["file"]).status_code, 200)
        with Image.open(io.BytesIO(self.client.get("/v1/album/" + photo["thumb"]).content)) as thumb:
            self.assertEqual((thumb.format, max(thumb.size)), ("JPEG", 480))
        self.assertEqual(self.client.get("/v1/album/..%2fwavechat-album.sqlite3").status_code, 404)

    def test_an_album_picture_never_reaches_the_chat(self):
        sent = []

        class Bridge:
            def private_destination(self, _):
                return False

            async def publish_upload(self, *args):
                sent.append(args)
        self.upload.own_bridge = lambda: Bridge()
        self.assertEqual(self.say("album_add", png("#111111")).status_code, 200)
        self.assertEqual(self.say("from_the_future", png("#222222")).status_code, 404)
        self.assertEqual(sent, [])
        self.assertEqual(list((self.home / "data/media").glob("*")), [])
        self.assertEqual(self.say("", png("#333333")).status_code, 200)
        self.assertEqual(len(sent), 1)

    def test_same_picture_twice(self):
        first = self.say("album_add", png("#aa3333")).json()
        self.as_("AmISalt", SALT)
        again = self.say("album_add", png("#aa3333")).json()
        self.assertFalse(again["new"])
        self.assertEqual(again["photo"]["id"], first["photo"]["id"])

    def test_uploader_or_operator_deletes(self):
        photo = self.say("album_add", png("#33aa33")).json()["photo"]
        self.as_("AmISalt", SALT)
        self.assertFalse(self.say("album_list").json()["photos"][0]["canDelete"])
        self.assertEqual(self.say("album_delete", photoId=str(photo["id"])).status_code, 403)
        self.as_("Op", OP)
        self.assertTrue(self.say("album_list").json()["photos"][0]["canDelete"])
        self.assertEqual(self.say("album_delete", photoId=str(photo["id"])).json()["status"], "deleted")
        self.assertEqual(self.say("album_list").json()["photos"], [])
        self.assertEqual(list((self.home / "data/album").glob("*")), [])

    def test_a_broken_picture_is_refused(self):
        self.assertEqual(self.say("album_add", b"not a picture").status_code, 400)
        self.assertEqual(self.say("album_add").status_code, 400)

    def test_hello_says_there_is_an_album(self):
        self.assertTrue(self.client.get("/hello").json()["capabilities"]["album"])


class Off(Album):
    env = {"W4VE_UPLOADS": "false"}

    def test_off(self):
        self.assertEqual(self.say("album_add", png("#444444")).status_code, 404)
        self.assertFalse(self.client.get("/hello").json()["capabilities"]["album"])


for _name in [n for n in vars(Album) if n.startswith("test_")]:
    setattr(Off, _name, None)

if __name__ == "__main__":
    unittest.main()
