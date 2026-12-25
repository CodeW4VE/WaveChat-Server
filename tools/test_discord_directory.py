"""Who may post where, asked of Discord's own permissions and the account link.

Plain objects stand in for discord.py: what is being tested is the rule, not
the library. The rules: a player's screenshot channels are exactly the ones
Discord lets their linked account post pictures in and the bot publish to, a
player without a link gets only what everybody gets, pictures from Discord
come from whoever may attach files (or the roles the community chose), and a
channel handed to the client earlier is checked again when it is used.
"""
import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from hub import config, discord_directory as directory  # noqa: E402


def perms(view=True, send=True, attach=True, embed=True):
    return SimpleNamespace(view_channel=view, send_messages=send, attach_files=attach, embed_links=embed)


class Channel:
    def __init__(self, cid, name, rules, category=None, position=0):
        self.id, self.name, self.rules = cid, name, rules
        self.category, self.position = category, position

    def permissions_for(self, who):
        return self.rules.get(getattr(who, "id", who), self.rules.get("default", perms(False, False, False, False)))


class Guild:
    def __init__(self, channels, members=()):
        self.text_channels = channels
        self.members = list(members)
        self.default_role = "everyone"
        self.me = SimpleNamespace(id="bot")

    def get_member(self, mid):
        return next((m for m in self.members if m.id == mid), None)

    async def fetch_member(self, mid):
        raise LookupError("not here")


class Links:
    def __init__(self, rows):
        self.rows = rows

    def links(self, subjects=(), discord_ids=()):
        return [row for row in self.rows if row["subject"] in subjects or row["discord_id"] in discord_ids]


def run(coroutine):
    return asyncio.run(coroutine)


ALICE = SimpleNamespace(id=11, name="alice", display_name="Ali", bot=False, roles=[])
GENERAL = SimpleNamespace(name="General Channels", position=1)
STAFF = SimpleNamespace(name="Staff", position=0)


class ScreenshotChannels(unittest.TestCase):
    def setUp(self):
        everyone = {"bot": perms(), "everyone": perms(), 11: perms()}
        members_only = {"bot": perms(), 11: perms()}
        no_bot = {"bot": perms(embed=False), "everyone": perms(), 11: perms()}
        no_attach = {"bot": perms(), "everyone": perms(attach=False), 11: perms(attach=False)}
        self.guild = Guild([
            Channel(1, "chat-in-game", everyone, GENERAL, 0),
            Channel(2, "pictures", everyone, GENERAL, 1),
            Channel(3, "members-cave", members_only, GENERAL, 2),
            Channel(4, "bot-cant-embed", no_bot, GENERAL, 3),
            Channel(5, "no-files", no_attach, GENERAL, 4),
            Channel(6, "staff", {"bot": perms()}, STAFF, 0),
        ], members=[ALICE])
        self.links = Links([{"subject": "minecraft:alice", "discord_id": "11",
                             "minecraft_name": "Alice", "discord_name": "alice"}])

    def names(self, rows):
        return [row["name"] for row in rows]

    def test_a_linked_player_gets_what_discord_lets_them_post_pictures_in(self):
        member = run(directory.linked_member(self.guild, self.links, "minecraft:alice"))
        rows = directory.selectable_channels(self.guild, member, self.guild.me, 1)
        self.assertEqual(self.names(rows), ["chat-in-game", "pictures", "members-cave"])
        self.assertTrue(rows[0]["bridge"])
        self.assertEqual(rows[1]["category"], "General Channels")

    def test_without_a_link_only_what_everybody_gets(self):
        member = run(directory.linked_member(self.guild, self.links, "minecraft:stranger"))
        self.assertIsNone(member)
        rows = directory.selectable_channels(self.guild, member, self.guild.me, 1)
        self.assertEqual(self.names(rows), ["chat-in-game", "pictures"])

    def test_no_category_names_and_no_ids_anywhere(self):
        source = Path(directory.__file__).read_text(encoding="utf-8")
        # As code, not as the docstring that says what this replaced.
        for literal in ("'members cave'", '"members cave"', "'general channels'", '"general channels"'):
            self.assertNotIn(literal, source.lower())
        self.assertNotRegex(source, r"\b\d{17,20}\b")

    def test_a_member_who_left_is_treated_as_unlinked(self):
        links = Links([{"subject": "minecraft:gone", "discord_id": "99",
                         "minecraft_name": "Gone", "discord_name": "gone"}])
        self.assertIsNone(run(directory.linked_member(self.guild, links, "minecraft:gone")))


class MediaFromDiscord(unittest.TestCase):
    def test_whoever_may_attach_files_in_the_bridge(self):
        channel = Channel(1, "chat", {11: perms(attach=True), 12: perms(attach=False)})
        with mock.patch.object(config, "DISCORD_MEDIA_ROLES", []):
            self.assertTrue(directory.can_send_media(channel, SimpleNamespace(id=11, roles=[])))
            self.assertFalse(directory.can_send_media(channel, SimpleNamespace(id=12, roles=[])))

    def test_chosen_roles_win_when_there_are_any(self):
        channel = Channel(1, "chat", {11: perms(attach=True)})
        trusted = SimpleNamespace(id=12, roles=[SimpleNamespace(id=500)])
        with mock.patch.object(config, "DISCORD_MEDIA_ROLES", ["500"]):
            self.assertTrue(directory.can_send_media(channel, trusted))
            self.assertFalse(directory.can_send_media(channel, SimpleNamespace(id=11, roles=[])))


class Mentions(unittest.TestCase):
    def test_members_who_see_the_bridge_with_their_minecraft_name(self):
        bob = SimpleNamespace(id=12, name="bob", display_name="Bob", bot=False)
        hidden = SimpleNamespace(id=13, name="hidden", display_name="Hidden", bot=False)
        bot = SimpleNamespace(id=14, name="somebot", display_name="Bot", bot=True)
        guild = Guild([], members=[ALICE, bob, hidden, bot])
        channel = Channel(1, "chat", {11: perms(), 12: perms(), 14: perms(), 13: perms(view=False)})
        links = Links([{"subject": "minecraft:alice", "discord_id": "11",
                        "minecraft_name": "Alice", "discord_name": "alice"}])
        rows = run(directory.mention_candidates(guild, channel, links))
        self.assertEqual([row["name"] for row in rows], ["alice", "bob"])
        self.assertEqual(rows[0]["ign"], "Alice")
        self.assertEqual(rows[0]["mention"], "Ali")

    def test_an_alias_two_people_share_is_not_used(self):
        a = SimpleNamespace(id=21, name="sam_a", display_name="Sam", bot=False)
        b = SimpleNamespace(id=22, name="sam_b", display_name="Sam", bot=False)
        guild = Guild([], members=[a, b])
        channel = Channel(1, "chat", {21: perms(), 22: perms()})
        rows = run(directory.mention_candidates(guild, channel, Links([])))
        self.assertEqual({row["mention"] for row in rows}, {"sam_a", "sam_b"})


class PicturesIntoTheBridge(unittest.TestCase):
    """Found by review: the bridge channel skipped the permission check."""

    def bridge(self, rights):
        from hub import bridge as module
        channel = Channel(1, "chat-in-game", {11: rights, "bot": perms()})
        guild = Guild([channel], members=[ALICE])
        hub = module.Bridge.__new__(module.Bridge)
        hub.links = Links([{"subject": "minecraft:alice", "discord_id": "11",
                            "minecraft_name": "Alice", "discord_name": "alice"}])
        hub._guild = lambda: (channel, guild)
        hub.native = None
        hub.said = []
        hub.guardian = SimpleNamespace(say=lambda who, text: hub.said.append(text))
        async def to_discord(who, text, quiet=False):
            hub.said.append("discord:" + text)
        hub._to_discord = to_discord
        return hub

    def publish(self, hub, subject):
        with mock.patch.object(config, "PUBLIC_URL", "https://hub.example"),                 mock.patch.dict(sys.modules, {"discord": sys.modules.get("discord") or SimpleNamespace()}):
            run(hub.publish_upload("Alice", subject, "a.png", 10, 10))

    def test_a_linked_player_who_lost_attach_files_cannot_post_there(self):
        hub = self.bridge(perms(attach=False))
        with self.assertRaises(PermissionError):
            self.publish(hub, "minecraft:alice")
        self.assertEqual(hub.said, [])

    def test_a_linked_player_who_may_attach_posts_to_game_and_discord(self):
        hub = self.bridge(perms())
        self.publish(hub, "minecraft:alice")
        self.assertEqual(len(hub.said), 2)

    def test_an_unlinked_player_posts_as_before_linking_existed(self):
        hub = self.bridge(perms(attach=False))
        self.publish(hub, "minecraft:bob")
        self.assertEqual(len(hub.said), 2)


class PicturesIntoAnotherChannel(unittest.TestCase):
    """A picture for a chosen channel is a Discord attachment, never a hub URL."""

    def bridge(self):
        from hub import bridge as module
        chat = Channel(1, "chat-in-game", {11: perms(), "bot": perms()})
        staff = Channel(2, "staff", {11: perms(), "bot": perms()})
        staff.sent = []

        async def send(**sent):
            staff.sent.append(sent)
        staff.send = send
        guild = Guild([chat, staff], members=[ALICE])
        guild.get_channel = lambda cid: {1: chat, 2: staff}[cid]
        hub = module.Bridge.__new__(module.Bridge)
        hub.links = Links([{"subject": "minecraft:alice", "discord_id": "11",
                            "minecraft_name": "Alice", "discord_name": "alice"}])
        hub._guild = lambda: (chat, guild)
        hub._alias_time, hub._alias_map = 0, {}
        return hub, staff

    def fake_discord(self):
        class Embed:
            def __init__(self, description, color):
                self.description, self.image, self.author = description, None, None

            def set_author(self, name, icon_url):
                self.author = name

            def set_image(self, url):
                self.image = url
        return SimpleNamespace(Embed=Embed, AllowedMentions=lambda **kw: kw,
                               File=lambda data, filename: SimpleNamespace(data=data.read(), filename=filename))

    def test_the_picture_goes_to_discord_as_a_file(self):
        hub, staff = self.bridge()
        self.assertTrue(hub.private_destination("2"))
        self.assertFalse(hub.private_destination("1"))
        self.assertFalse(hub.private_destination(""))
        with mock.patch.dict(sys.modules, {"discord": self.fake_discord()}):
            run(hub.publish_attachment("Alice", "minecraft:alice", b"PNG", "png", "look", "2"))
        sent = staff.sent[0]
        self.assertEqual(sent["file"].data, b"PNG")
        self.assertEqual(sent["embed"].image, "attachment://screenshot.png")
        self.assertEqual(sent["embed"].description, "look")

    def test_the_caption_reads_like_chat_and_pings_people_only(self):
        from hub import bridge as module
        hub, staff = self.bridge()

        async def aliases():
            return {"bob": "222222"}
        hub._aliases = aliases
        with mock.patch.dict(sys.modules, {"discord": self.fake_discord()}), \
                mock.patch.object(module, "glyph_names", lambda: {"\ue000": "kekw"}):
            run(hub.publish_attachment("Alice", "minecraft:alice", b"PNG", "png",
                                       "look \ue000 @Bob @everyone", "2"))
        sent = staff.sent[0]
        self.assertEqual(sent["embed"].description, "look :kekw: <@222222> @everyone")
        self.assertEqual(sent["content"], "<@222222>", "an embed never pings: the ping goes in the message")
        self.assertEqual(sent["allowed_mentions"], {"everyone": False, "roles": False, "users": True,
                                                    "replied_user": False})

    def test_a_channel_the_player_may_not_post_in_is_refused(self):
        hub, staff = self.bridge()
        with mock.patch.dict(sys.modules, {"discord": self.fake_discord()}):
            with self.assertRaises(PermissionError):
                run(hub.publish_attachment("Bob", "minecraft:bob", b"PNG", "png", "", "2"))
        self.assertEqual(staff.sent, [])

    def test_a_stored_picture_never_goes_to_another_channel_by_url(self):
        hub, staff = self.bridge()
        with mock.patch.object(config, "PUBLIC_URL", "https://hub.example"):
            with self.assertRaises(PermissionError):
                run(hub.publish_upload("Alice", "minecraft:alice", "a.png", 10, 10, "", "2"))
        self.assertEqual(staff.sent, [])


class TextBothWays(unittest.TestCase):
    """The bridge turns Discord's codes into readable chat and back."""

    def bridge(self):
        from hub import bridge as module
        hub = module.Bridge.__new__(module.Bridge)
        hub.links = Links([{"subject": "minecraft:alice", "discord_id": "123456",
                            "minecraft_name": "Alice", "discord_name": "alice_dc"}])
        hub.last_error = ""
        hub._alias_map, hub._alias_time = {}, 0.0
        hub._emoji_files = {}
        return hub

    def test_discord_codes_become_readable_chat(self):
        hub = self.bridge()
        guild = SimpleNamespace(emojis=[SimpleNamespace(id=111111, name="kekw", animated=False)],
                                get_role=lambda rid: None, get_channel=lambda cid: SimpleNamespace(name="general"))
        message = SimpleNamespace(guild=guild, mentions=[SimpleNamespace(id=123456, display_name="Ali")])
        async def fetched(eid, animated):
            return "abc.png"
        hub._external_emoji = fetched
        line = run(hub._readable(message, "<@123456> <:kekw:111111> <:pog:333333> <#999999>"))
        self.assertEqual(line, "@Alice :kekw: :pog: [emo:abc.png:333333] #general")

    def test_pictures_go_to_discord_as_attachments(self):
        # 4-nov: MineWave's pictures broke in Discord after a week, because the
        # message only linked to a media folder that keeps them seven days.
        import tempfile
        hub = self.bridge()
        sent = []

        class Channel:
            async def send(self, content, allowed_mentions, files=None):
                sent.append((content, files))
        with tempfile.TemporaryDirectory() as media:
            Path(media, "abc123.png").write_bytes(b"\x89PNG fake")
            hub.client = SimpleNamespace(get_channel=lambda cid: Channel())
            hub.webhook_url = ""
            hub.sent_out = 0
            hub._guild = lambda: (None, None)
            fake = SimpleNamespace(AllowedMentions=lambda **flags: flags,
                                   File=lambda path, filename: SimpleNamespace(path=path, filename=filename))
            with mock.patch.dict(sys.modules, {"discord": fake}), \
                    mock.patch.object(config, "DISCORD_CHANNEL", "42"), \
                    mock.patch.object(config, "MEDIA_DIR", Path(media)):
                run(hub._to_discord("Bob", "mira [img:abc123.png:10x10]"))
                run(hub._to_discord("Bob", "vieja [img:gone99.png:10x10]"))
        self.assertEqual([f.filename for f in sent[0][1]], ["abc123.png"])
        self.assertNotIn("[img:", sent[0][0])
        self.assertIsNone(sent[1][1])  # no file on disk: no attachment, the token stays for the link

    def test_chat_becomes_emojis_and_one_real_ping(self):
        hub = self.bridge()
        sent = []

        class Channel:
            async def send(self, content, allowed_mentions):
                sent.append((content, allowed_mentions))
        guild = SimpleNamespace(emojis=[SimpleNamespace(id=111111, name="kekw", animated=False)])
        hub.client = object()
        hub.webhook_url = ""
        hub.sent_out = 0
        hub._guild = lambda: (None, guild)
        async def aliases():
            return {"alice": "123456"}
        hub._aliases = aliases
        fake = SimpleNamespace(AllowedMentions=lambda **flags: flags)
        with mock.patch.dict(sys.modules, {"discord": fake}), \
                mock.patch.object(config, "DISCORD_CHANNEL", "42"):
            hub.client = SimpleNamespace(get_channel=lambda cid: Channel())
            run(hub._to_discord("Bob", "gg :kekw: @Alice"))
        self.assertEqual(sent[0][0], "**Bob**: gg <:kekw:111111> <@123456>")
        self.assertEqual(sent[0][1], {"everyone": False, "roles": False, "users": True, "replied_user": False})


class UploadUsesTheHubsOwnBot(unittest.TestCase):
    """The upload half stops asking another container found by docker inspect."""

    def test_channels_and_members_come_from_the_bridge(self):
        try:
            from hub import upload
        except Exception as missing:    # noqa: BLE001 - multipart etc. only in the Linux deps
            self.skipTest("upload dependencies: %s" % missing)

        class Fake:
            async def screenshot_channels(self, subject):
                self.subject = subject
                return [{"id": "1", "name": "chat", "category": "", "bridge": True}]

            async def mentions(self):
                return [{"id": "11", "name": "alice", "display": "Ali", "ign": "Alice", "mention": "Ali"}]

        fake = Fake()
        with mock.patch.object(upload, "BOT_UUID", ""), mock.patch.object(upload, "own_bridge", return_value=fake):
            reply = run(upload.channel_list("Alice", "466a0fbd-7b87-431c-ab58-c1887f577deb"))
            self.assertIn(b'"chat"', reply.body)
            self.assertEqual(fake.subject, "minecraft:466a0fbd7b87431cab58c1887f577deb")
            self.assertIn(b'"Ali"', run(upload.member_list("Alice")).body)


if __name__ == "__main__":
    unittest.main()
