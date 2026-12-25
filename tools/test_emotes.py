"""Publisher contracts with real PNG/GIF data and Discord HTTP stubbed."""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("W4VE_DATA_DIR", tempfile.mkdtemp(prefix="emotes-data-"))
from hub import emotes


def emoji(eid, name="face", animated=False):
    return dict(id=str(eid), name=name, animated=animated)


class Publisher(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.emojis = [emoji(100)]
        self.downloads, self.calls = [], []
        self.guilds = [{"id": "12"}]
        self.config = patch.multiple(emotes.config, DISCORD_GUILD="", DISCORD_CHANNEL="", DISCORD_TOKEN="t")
        self.config.start()
        self.addCleanup(self.config.stop)
        for name, value in (("_get", self.get), ("_download", self.download)):
            p = patch.object(emotes, name, value)
            p.start()
            self.addCleanup(p.stop)

    def get(self, path, token):
        self.calls.append(path)
        if path.startswith("/channels/"):
            return {"guild_id": "12"}
        if path.startswith("/users/"):
            return self.guilds
        return self.emojis

    def download(self, url, destination):
        self.downloads.append(url)
        image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        image.paste((255, 0, 0, 255), (10, 20, 50, 44))
        if ".gif?" in url:
            image.save(destination, format="GIF", save_all=True,
                       append_images=[Image.new("RGBA", (64, 64), "blue")], duration=[80, 120], loop=0)
        else:
            image.save(destination, format="PNG")

    def sync(self, **kw):
        return emotes.sync(folder=self.folder, **kw)

    def manifest(self):
        return emotes.read_manifest(self.folder)

    def by_id(self):
        return {e["id"]: e for e in self.manifest()["emotes"]}

    def test_only_guild_without_id(self):
        self.assertEqual(self.sync(), 0)
        self.assertEqual(self.manifest()["guild"], "12")
        self.assertIn("/users/@me/guilds?limit=2", self.calls)

    def test_bridge_guild_wins_over_other_memberships(self):
        self.guilds = [{"id": "1"}, {"id": "2"}]
        self.assertEqual(self.sync(channel="99"), 0)
        self.assertEqual(self.calls[0], "/channels/99")
        self.assertFalse(any(p.startswith("/users/") for p in self.calls))

    def test_explicit_override_is_compatible(self):
        self.assertEqual(self.sync(guild="34", channel=""), 0)
        self.assertEqual(self.calls[0], "/guilds/34/emojis")

    def test_legacy_guild_cannot_override_a_different_bridge_community(self):
        self.assertEqual(self.sync(guild="34", channel="99"), 1)
        self.assertFalse((self.folder / emotes.MANIFEST).exists())

    def test_ambiguous_or_absent_guild_does_not_publish(self):
        for guilds in ([], [{"id": "1"}, {"id": "2"}]):
            self.guilds = guilds
            self.assertEqual(self.sync(), 1)
            self.assertFalse((self.folder / emotes.MANIFEST).exists())

    def test_unreachable_bridge_does_not_fall_back(self):
        with patch.object(emotes, "_get", side_effect=OSError("offline")):
            self.assertEqual(self.sync(channel="99"), 1)
        self.assertFalse((self.folder / emotes.REGISTRY).exists())

    def test_append_rename_delete_and_recreate_same_name(self):
        self.emojis += [emoji(101, "dance", True)]
        self.assertEqual(self.sync(), 0)
        first = self.by_id()
        self.emojis = [emoji(100, "renamed"), emoji(102, "dance")]
        self.assertEqual(self.sync(), 0)
        second = self.by_id()
        self.assertEqual(second["100"]["codepoint"], first["100"]["codepoint"])
        self.assertEqual(second["100"]["file"], "100.png")
        self.assertFalse(second["101"]["active"])
        self.assertTrue(second["101"]["retired"])
        self.assertEqual(second["102"]["codepoint"], "U+E002")
        self.assertTrue((self.folder / "101.gif").exists())

    def test_reappearing_id_is_reactivated(self):
        self.sync()
        self.emojis = []
        self.sync()
        self.emojis = [emoji(100)]
        self.sync()
        self.assertTrue(self.by_id()["100"]["active"])
        self.assertFalse(self.by_id()["100"]["retired"])

    def test_png_transparent_border_is_trimmed(self):
        self.sync()
        with Image.open(self.folder / "100.png") as image:
            self.assertEqual(image.size, (40, 24))

    def test_animated_gif_keeps_frames_and_delays(self):
        self.emojis = [emoji(100, animated=True)]
        self.sync()
        self.assertEqual(self.by_id()["100"]["gif"], "100.gif")
        with Image.open(self.folder / "100.gif") as image:
            self.assertEqual(image.n_frames, 2)
            self.assertEqual(image.info["duration"], 80)
            image.seek(1)
            self.assertEqual(image.info["duration"], 120)

    def test_no_change_is_stable_and_does_not_download(self):
        self.sync()
        first = self.manifest()
        self.downloads.clear()
        self.sync()
        self.assertEqual(self.manifest(), first)
        self.assertEqual(self.downloads, [])

    def test_version_changes_within_same_second(self):
        self.sync()
        first = self.manifest()["version"]
        self.emojis.append(emoji(101, "new"))
        self.sync()
        self.assertNotEqual(first, self.manifest()["version"])

    def test_existing_manifest_migrates_without_renumbering_or_network_assets(self):
        old = dict(id="100", name="face", codepoint="U+E105", animated=False, file="face.png")
        self.download("stub.png?", self.folder / "face.png")
        (self.folder / emotes.MANIFEST).write_text(json.dumps({"emotes": [old]}))
        self.downloads.clear()
        self.assertEqual(self.sync(), 0)
        self.assertEqual(self.by_id()["100"]["codepoint"], "U+E105")
        self.assertEqual(self.downloads, [])
        self.emojis.append(emoji(101, "next"))
        self.sync()
        self.assertEqual(self.by_id()["101"]["codepoint"], "U+E106")

    def test_corrupt_registry_never_renumbers(self):
        self.sync()
        before = (self.folder / emotes.MANIFEST).read_bytes()
        (self.folder / emotes.REGISTRY).write_text("{")
        self.assertEqual(self.sync(), 1)
        self.assertEqual((self.folder / emotes.MANIFEST).read_bytes(), before)

    def test_duplicate_published_codepoints_refused(self):
        record = {"emotes": [dict(id=str(i), name="n", codepoint="U+E000") for i in (1, 2)]}
        (self.folder / emotes.MANIFEST).write_text(json.dumps(record))
        self.assertEqual(self.sync(), 1)

    def test_incomplete_registry_restore_cannot_reassign_published_slots(self):
        self.sync()
        record = json.loads((self.folder / emotes.REGISTRY).read_text())
        record["emotes"] = []
        (self.folder / emotes.REGISTRY).write_text(json.dumps(record))
        self.emojis = [emoji(101, "replacement")]
        self.assertEqual(self.sync(), 1)
        self.assertEqual(self.by_id()["100"]["codepoint"], "U+E000")

    def test_failed_download_reserves_id_but_preserves_public_manifest(self):
        self.sync()
        before = self.manifest()
        self.emojis.append(emoji(101, "bad"))
        with patch.object(emotes, "_download", side_effect=OSError("broken")):
            self.assertEqual(self.sync(), 1)
        self.assertEqual(self.manifest(), before)
        self.emojis = [emoji(102, "later")]
        self.assertEqual(self.sync(), 0)
        self.assertEqual(self.by_id()["102"]["codepoint"], "U+E002")

    def test_malformed_emoji_response_preserves_registry(self):
        self.sync()
        before = (self.folder / emotes.REGISTRY).read_bytes()
        self.emojis.append(emoji("../../outside", "bad"))
        self.assertEqual(self.sync(), 1)
        self.assertEqual((self.folder / emotes.REGISTRY).read_bytes(), before)

    def test_storage_cannot_change_communities(self):
        self.sync()
        before = self.manifest()
        said = io.StringIO()
        with redirect_stderr(said):
            self.assertEqual(self.sync(guild="99"), 1)
        self.assertEqual(self.manifest(), before)
        # The owner reads what to do, not only that it refused.
        self.assertIn("move %s aside" % self.folder, said.getvalue())

    def test_exhaustion_is_explicit(self):
        with self.assertRaises(ValueError):
            emotes.next_codepoint([{"codepoint": "U+F8FF"}])

    def bot_registry(self):
        """A bot like MineWave's: a re-uploaded emote (old Sadge retired, new
        sadge active), one deleted from Discord, pictures named after the emote."""
        pictures = self.folder / "bot_pub"
        pictures.mkdir()
        registry = {
            "100": {"name": "Bedge", "codepoint": "U+E000", "animated": False, "active": True},
            "101": {"name": "COMEHEREKID", "codepoint": "U+E001", "animated": True, "active": True},
            "102": {"name": "Sadge", "codepoint": "U+E022", "animated": False, "active": False},
            "103": {"name": "EyEs", "codepoint": "U+E004", "animated": False, "active": False},
            "104": {"name": "sadge", "codepoint": "U+E08D", "animated": False, "active": True},
        }
        for name in ("bedge", "comeherekid", "sadge", "eyes"):
            Image.new("RGBA", (32, 32), "green").save(pictures / (name + ".png"))
        Image.new("RGBA", (32, 32), "blue").save(pictures / "comeherekid.gif", format="GIF")
        path = self.folder / "emote_registry.json"
        path.write_text(json.dumps(registry))
        return path, pictures

    def test_bot_registry_is_taken_over_without_renumbering(self):
        path, pictures = self.bot_registry()
        hub = self.folder / "hub"
        self.assertEqual(emotes.import_bot_registry(path, pictures, hub), 5)
        # Discord today: the three active ones plus a brand new emoji.
        self.emojis = [emoji(100, "Bedge"), emoji(101, "COMEHEREKID", True), emoji(104, "sadge"), emoji(200, "new")]
        self.assertEqual(emotes.sync(folder=hub), 0)
        published = {e["name"]: e for e in emotes.read_manifest(hub)["emotes"]}
        self.assertEqual(published["Bedge"]["codepoint"], "U+E000")
        self.assertEqual(published["Sadge"]["codepoint"], "U+E022")
        self.assertTrue(published["Sadge"]["retired"])
        self.assertTrue(published["EyEs"]["retired"])
        self.assertEqual(published["sadge"]["codepoint"], "U+E08D")
        self.assertEqual(published["new"]["codepoint"], "U+E08E", "a new emoji goes after the last one")
        # Only the new emoji was fetched: the bot's pictures were reused,
        # including those of emojis Discord no longer has.
        self.assertEqual([u for u in self.downloads if "/200." not in u], [])

    def test_bot_import_refuses_a_hub_that_already_has_emotes(self):
        path, pictures = self.bot_registry()
        hub = self.folder / "hub"
        emotes.import_bot_registry(path, pictures, hub)
        with self.assertRaises(ValueError):
            emotes.import_bot_registry(path, pictures, hub)

    def test_bot_import_refuses_retired_emote_without_picture(self):
        path, pictures = self.bot_registry()
        (pictures / "eyes.png").unlink()
        with self.assertRaises(ValueError) as caught:
            emotes.import_bot_registry(path, pictures, self.folder / "hub")
        self.assertIn("EyEs", str(caught.exception))
        self.assertFalse((self.folder / "hub" / emotes.REGISTRY).exists())

    def test_bot_import_refuses_duplicate_codepoints(self):
        path, pictures = self.bot_registry()
        data = json.loads(path.read_text())
        data["104"]["codepoint"] = "U+E022"
        path.write_text(json.dumps(data))
        with self.assertRaises(ValueError):
            emotes.import_bot_registry(path, pictures, self.folder / "hub")

    def test_overlapping_publishers_cannot_allocate(self):
        with emotes._publisher_lock(self.folder):
            self.assertEqual(self.sync(), 1)
            self.assertFalse((self.folder / emotes.REGISTRY).exists())
        self.assertEqual(self.sync(), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
