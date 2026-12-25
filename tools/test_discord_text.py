"""Discord's text in the game and the game's in Discord, read by people.

What is checked: emojis become names a player without the mod can read (and
other servers' emojis carry their picture for the mod), people become their
Minecraft names, and the way back gives real emojis and real pings, but never
for a name two people share and never inside an e-mail address.
"""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from hub import discord_text as text  # noqa: E402


class ToTheGame(unittest.TestCase):
    def test_our_emojis_become_their_names(self):
        self.assertEqual(text.to_game("gg <:kekw:111111> <a:dance:222222>", own={"111111", "222222"}),
                         "gg :kekw: :dance:")

    def test_other_servers_emojis_bring_their_picture(self):
        line = text.to_game("<:pog:333333>", external={"333333": "abc.png"})
        self.assertEqual(line, ":pog: [emo:abc.png:333333]")

    def test_a_picture_that_did_not_arrive_still_reads(self):
        self.assertEqual(text.to_game("<:pog:333333>", external={"333333": None}), ":pog:")

    def test_people_roles_and_channels_by_name(self):
        line = text.to_game("<@123456> and <@!123457> in <#999999>, ping <@&555555> <@777777>",
                            users={"123456": "TVTvirus", "123457": "Ali"},
                            roles={"555555": "Builders"}, channels={"999999": "general"})
        self.assertEqual(line, "@TVTvirus and @Ali in #general, ping @Builders <@777777>")

    def test_what_a_message_names(self):
        self.assertEqual(text.mentioned("<@123456> <@&555555> <#999999>"),
                         (["123456"], ["555555"], ["999999"]))
        self.assertEqual(text.emoji_ids("<a:dance:222222>"), [(True, "dance", "222222")])


class ToDiscord(unittest.TestCase):
    EMOJIS = {"kekw": (False, "111111"), "dance": (True, "222222")}

    def test_names_become_our_emojis(self):
        self.assertEqual(text.to_discord("gg :KEKW: :dance: :nope:", emojis=self.EMOJIS),
                         "gg <:KEKW:111111> <a:dance:222222> :nope:")

    def test_a_picture_becomes_its_address(self):
        line = text.to_discord("look [img:ab12.png:640x360]", media="https://hub.example/v1/media/")
        self.assertEqual(line, "look \nhttps://hub.example/v1/media/ab12.png")
        self.assertEqual(text.to_discord("[img:ab12.png:1x1]"), "[img:ab12.png:1x1]")

    def test_a_glyph_from_the_mod_becomes_our_emoji(self):
        # What the mod writes is the glyph, not the name: U+E000 is kekw here.
        # A retired glyph (re-uploaded emoji) finds the live one by name; a
        # deleted one reads as its name instead of a box.
        glyphs = {"": "kekw", "": "Dance", "": "EyEs"}
        self.assertEqual(text.to_discord("gg    ", emojis=self.EMOJIS, glyphs=glyphs),
                         "gg <:kekw:111111> <a:Dance:222222> :EyEs: ")

    def test_a_saved_emoji_goes_back_as_itself(self):
        self.assertEqual(text.to_discord(":pog: [dmo:333333.gif]"), "<a:pog:333333>")

    def test_at_name_pings_the_one_person_with_that_name(self):
        aliases = text.unique_aliases([
            {"id": "1", "name": "alice_dc", "display": "Ali", "ign": "Alice"},
            {"id": "2", "name": "bob", "display": "Ali", "ign": "Bob"},
        ])
        self.assertEqual(aliases, {"alice_dc": "1", "alice": "1", "bob": "2"})
        line = text.to_discord("@Alice @bob @Ali mail me at a@alice.com", aliases=aliases)
        self.assertEqual(line, "<@1> <@2> @Ali mail me at a@alice.com")


class GlyphsFromTheManifest(unittest.TestCase):
    """The bridge learns the glyphs from the manifest the hub publishes."""

    def setUp(self):
        import json
        import os
        import tempfile
        from unittest.mock import patch
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        os.environ.setdefault("W4VE_DATA_DIR", self.tmp.name)
        from hub import bridge
        self.bridge = bridge
        folder = Path(self.tmp.name)
        (folder / "manifest.json").write_text(json.dumps({"emotes": [
            {"name": "kekw", "codepoint": "U+E000"},
            {"name": "Sadge", "codepoint": "U+E022", "retired": True},
            {"name": "bad name", "codepoint": "U+E001"},
        ]}))
        p = patch.object(bridge.config, "EMOTE_DIR", folder)
        p.start()
        self.addCleanup(p.stop)
        bridge._GLYPHS.update(mtime=None, map={})

    def test_glyphs_and_retired_glyphs_are_known(self):
        self.assertEqual(self.bridge.glyph_names(), {"\ue000": "kekw", "\ue022": "Sadge"})

    def test_a_reaction_from_the_picker_is_the_emoji(self):
        from types import SimpleNamespace
        sadge = SimpleNamespace(name="sadge", id=5)
        guild = SimpleNamespace(emojis=[sadge])
        self.assertIs(self.bridge.Bridge._discord_emoji("\ue022", guild), sadge)
        self.assertEqual(self.bridge.Bridge._discord_emoji("\U0001F440", guild), "\U0001F440")


if __name__ == "__main__":
    unittest.main()
