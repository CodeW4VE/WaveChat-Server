"""Discord is one more place a community's chat comes from, for every server.

Found on 22-oct: the bridge only read and wrote the console of the server the
hub lives next to, so a server that joined the community never saw Discord
and Discord never saw it. What is checked: a Discord line enters the store and
is due to every server, every server's chat reaches Discord signed with where
it came from, Discord's own lines are not echoed back, and the bridge's actor
can publish but never moderate.
"""
import asyncio
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
W4VE_ROOT = ROOT.parent / "w4ve"
sys.path[:0] = [str(ROOT), str(W4VE_ROOT), str(W4VE_ROOT / "sdk/client"), str(Path(__file__).parent)]
import api  # noqa: E402
from identity import Authority  # noqa: E402
from w4ve_client import W4VE, Denied as SdkDenied  # noqa: E402
from hub.native import NativeChat  # noqa: E402
from hub.core_store import BridgeActor, Denied  # noqa: E402
from test_authority_integration import signed  # noqa: E402

RESOURCES = [{"id": "channel:general", "name": "General",
              "operations": ["chat.read", "chat.publish", "chat.edit", "chat.delete", "chat.react"]}]


class DiscordInTheCommunity(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        operator = Path(self.temp.name) / "operator"
        local = Authority(operator / "w4ve/identity/authority.sqlite3")
        self.first = local.provision_binding("wavechat-server", "wavechat", RESOURCES)
        local.name_instance(self.first["community"], self.first["instance"], "smp")
        self.second = local.join_server(local.invite_server("wavechat-server", "cmp")["code"])
        self.api = api.Api(operator, address="127.0.0.1:0")
        ok, message = self.api.start()
        self.assertTrue(ok, message)
        self.addCleanup(self.api.stop)
        address = "127.0.0.1:%d" % self.api.httpd.server_address[1]
        service = W4VE(address=address, token=self.api.tokens.issue("wavechat", "identity"))
        self.native = NativeChat(service, self.first["community"], Path(self.temp.name) / "chat.sqlite3",
                                 (SdkDenied,))
        self.native.channels = [("general", "General")]
        self.native.publish_channel = "general"
        self.native.bind_community()

    def due(self):
        """Which servers have a delivery waiting, per message body."""
        with self.native.store._db() as db:
            rows = db.execute("""SELECT m.body, b.target FROM core_outbox o
                                 JOIN core_events e ON e.cursor=o.event
                                 JOIN core_messages m ON m.id=e.message
                                 JOIN core_bindings b ON b.id=o.binding""").fetchall()
        out = {}
        for row in rows:
            out.setdefault(row["body"], set()).add(row["target"])
        return out

    def test_a_discord_line_is_due_to_every_server(self):
        message = self.native.from_discord("123456789012345678", "alice_dc", "hi from discord")
        self.assertEqual(message["origin"], "discord")
        self.assertEqual(self.due()["hi from discord"], {self.first["instance"], self.second["instance"]})

    def test_the_bridge_actor_cannot_moderate(self):
        actor = BridgeActor(self.first["community"], "discord:1", "x", "discord")
        self.assertFalse(self.native.store._allowed(actor, "general", "chat.moderate"))
        stranger = BridgeActor(self.first["community"], "minecraft:" + "a" * 32, "x", "discord")
        with self.assertRaises(Denied):
            self.native.store.create(stranger, "general", "pretending", "n1")

    def test_every_servers_chat_reaches_discord_signed_and_discord_is_not_echoed(self):
        from hub import bridge as module
        hub = module.Bridge.__new__(module.Bridge)
        hub.native = self.native
        hub.last_error = ""
        sent = []

        async def to_discord(who, text, quiet=False, face=None):
            sent.append((who, text, face))
        hub._to_discord = to_discord
        player = self.native.authority.exchange(signed(self.second["secret"], community=self.second["community"],
                                                       instance=self.second["instance"], name="Alice"))

        async def scenario():
            task = asyncio.create_task(hub._feed())
            await asyncio.sleep(0.3)
            self.native.store.create(player, "general", "hi from cmp", "n2")
            self.native.from_discord("1", "bob_dc", "hi from discord")
            await asyncio.sleep(1.5)
            task.cancel()
        asyncio.run(scenario())
        self.assertEqual(sent, [("Alice [cmp]", "hi from cmp", "Alice")])

    def test_a_servers_own_lines_reach_the_others_and_discord_in_italics(self):
        from hub.core_store import SystemActor
        from hub import bridge as module
        cmp = self.second["instance"]
        actor = SystemActor(self.first["community"], "server:" + cmp, "cmp", cmp)
        hub = module.Bridge.__new__(module.Bridge)
        hub.native, hub.last_error, sent = self.native, "", []

        async def to_discord(who, text, quiet=False, face=None):
            sent.append((who, text, quiet))
        hub._to_discord = to_discord

        async def scenario():
            task = asyncio.create_task(hub._feed())
            await asyncio.sleep(0.3)
            self.native.store.create(actor, "general", "Alice joined cmp", "s1", already_delivered=True)
            await asyncio.sleep(1.5)
            task.cancel()
        asyncio.run(scenario())
        # As MineWave shows it (4-nov): the player, their server, the event in italics.
        self.assertEqual(sent, [("Alice [cmp]", "(joined CMP)", True)])
        self.assertEqual(self.due()["Alice joined cmp"], {self.first["instance"]})

    def test_a_server_cannot_speak_as_another_or_where_it_does_not_share(self):
        from hub.core_store import SystemActor
        cmp = self.second["instance"]
        impostor = SystemActor(self.first["community"], "server:" + self.first["instance"], "smp", cmp)
        with self.assertRaises(Denied):
            self.native.store.create(impostor, "general", "smp stopped", "s2", already_delivered=True)
        honest = SystemActor(self.first["community"], "server:" + cmp, "cmp", cmp)
        self.assertFalse(self.native.store._allowed(honest, "staff", "chat.publish"))

    def test_an_edit_or_deletion_in_the_game_reaches_the_same_discord_message(self):
        from hub import bridge as module
        from collections import OrderedDict
        hub = module.Bridge.__new__(module.Bridge)
        hub.native, hub.last_error, hub._mirrored = self.native, "", OrderedDict()
        changes = []

        async def to_discord(who, text, quiet=False, face=None):
            return 987654321

        async def mirror(sent, body):
            changes.append((sent, body))
        hub._to_discord, hub._mirror_change = to_discord, mirror
        player = self.native.authority.exchange(signed(self.second["secret"], community=self.second["community"],
                                                       instance=self.second["instance"], name="Alice"))

        async def scenario():
            task = asyncio.create_task(hub._feed())
            await asyncio.sleep(0.3)
            first = self.native.store.create(player, "general", "typo", "e1")
            await asyncio.sleep(1.3)
            self.native.store.edit(player, first["id"], "fixed", first["revision"], "e2")
            await asyncio.sleep(1.3)
            self.native.store.delete(player, first["id"], first["revision"] + 1, "e3")
            await asyncio.sleep(1.3)
            task.cancel()
        asyncio.run(scenario())
        self.assertEqual(changes, [(987654321, "fixed"), (987654321, None)])

    def test_an_edit_or_deletion_in_discord_reaches_the_same_line(self):
        created = self.native.from_discord("111", "alice_dc", "tpyo")
        edited = self.native.change_from_discord("111", "alice_dc", created["id"], "typo")
        self.assertEqual((edited["id"], edited["body"], edited["revision"]), (created["id"], "typo", 2))
        deleted = self.native.change_from_discord("111", "alice_dc", created["id"])
        self.assertTrue(deleted["deleted"])

    def test_nobody_in_discord_edits_somebody_elses_line(self):
        created = self.native.from_discord("111", "alice_dc", "mine")
        with self.assertRaises(Denied):
            self.native.change_from_discord("222", "mallory", created["id"], "not yours")

    def test_reactions_cross_both_ways(self):
        from hub import bridge as module
        from collections import OrderedDict
        hub = module.Bridge.__new__(module.Bridge)
        hub.native, hub.last_error = self.native, ""
        hub._mirrored, hub._mirrored_back, hub._discord_for_hub = OrderedDict(), OrderedDict(), {}
        hub._from_discord, hub._bot_reactions = OrderedDict(), {}
        mirrored = []

        async def mirror(hub_id, discord_message):
            mirrored.append((discord_message, sorted(self.native.store.game_reactions(hub_id))))
        hub._mirror_reactions = mirror
        player = self.native.authority.exchange(signed(self.second["secret"], community=self.second["community"],
                                                       instance=self.second["instance"], name="Alice"))
        # A line from Discord, and a player in the game reacting to it.
        came = self.native.from_discord("111", "alice_dc", "look at this")
        hub._from_discord[555] = came["id"]
        hub._discord_for_hub[came["id"]] = 555

        async def scenario():
            task = asyncio.create_task(hub._feed())
            await asyncio.sleep(0.3)
            self.native.store.react(player, came["id"], "♥", True, "r1")
            await asyncio.sleep(1.3)
            task.cancel()
        asyncio.run(scenario())
        self.assertEqual(mirrored, [(555, ["♥"])])
        # And somebody in Discord reacting to it: counted, but not as the game.
        payload = SimpleNamespace(message_id=555, user_id=222, emoji="🔥", member=SimpleNamespace(display_name="bob"))
        hub.client = SimpleNamespace(user=SimpleNamespace(id=999))
        asyncio.run(hub._reaction_from_discord(payload, True))
        with self.native.store._db() as db:
            emojis = {row["emoji"]: row["subject"] for row in db.execute(
                "SELECT emoji, subject FROM core_reactions WHERE message=?", (came["id"],))}
        self.assertEqual(emojis, {"♥": "minecraft:466a0fbd7b87431cab58c1887f577deb", "🔥": "discord:222"})
        self.assertEqual(self.native.store.game_reactions(came["id"]), {"♥"})

    def test_the_bot_puts_and_takes_its_reaction_as_the_game_does(self):
        from hub import bridge as module
        hub = module.Bridge.__new__(module.Bridge)
        hub.native, hub.last_error, hub._bot_reactions = self.native, "", {}
        calls = []

        class Partial:
            async def add_reaction(self, emoji):
                calls.append(("add", str(emoji)))

            async def remove_reaction(self, emoji, who):
                calls.append(("remove", str(emoji)))
        kekw = SimpleNamespace(name="kekw", id=1)
        kekw.__str__ = lambda: "<:kekw:1>"
        channel = SimpleNamespace(get_partial_message=lambda mid: Partial())
        hub._guild = lambda: (channel, SimpleNamespace(emojis=[kekw]))
        hub.client = SimpleNamespace(user=SimpleNamespace(id=999))
        player = self.native.authority.exchange(signed(self.second["secret"], community=self.second["community"],
                                                       instance=self.second["instance"], name="Alice"))
        line = self.native.store.create(player, "general", "nice", "q1")
        self.native.store.react(player, line["id"], "♥", True, "q2")
        asyncio.run(hub._mirror_reactions(line["id"], 777))
        self.native.store.react(player, line["id"], "♥", False, "q3")
        asyncio.run(hub._mirror_reactions(line["id"], 777))
        self.assertEqual(calls, [("add", "♥"), ("remove", "♥")])

    def test_replies_say_what_they_answer_both_ways(self):
        from hub import bridge as module
        from collections import OrderedDict
        player = self.native.authority.exchange(signed(self.second["secret"], community=self.second["community"],
                                                       instance=self.second["instance"], name="Alice"))
        first = self.native.from_discord("111", "bob_dc", "anyone online?")
        # From Discord: a reply to a known line arrives as a real reply.
        answer = self.native.from_discord("222", "carl_dc", "me", reply_to=first["id"])
        self.assertEqual(answer["reply_to"], first["id"])
        # A reply to a line that is gone still arrives, as plain words.
        self.native.store.delete(BridgeActor(self.first["community"], "discord:111", "bob_dc", "discord"),
                                 first["id"], first["revision"], "d1")
        late = self.native.from_discord("333", "dan_dc", "late", reply_to=first["id"])
        self.assertIsNone(late["reply_to"])
        # From the game: Discord gets a small line saying what it answers
        # (11-dic: the old bot's `-# ↪`), a link when that line is in Discord.
        hub = module.Bridge.__new__(module.Bridge)
        hub.native, hub.last_error = self.native, ""
        hub._mirrored, hub._mirrored_back, hub._discord_for_hub = OrderedDict(), OrderedDict(), {}
        hub._guild = lambda: (SimpleNamespace(id=20), SimpleNamespace(id=10))
        sent = []

        async def to_discord(who, text, quiet=False, face=None):
            sent.append(text)
        hub._to_discord = to_discord

        async def scenario():
            task = asyncio.create_task(hub._feed())
            await asyncio.sleep(0.3)
            self.native.store.create(player, "general", "same", "g1", answer["id"])
            await asyncio.sleep(1.3)
            # Once the bridge knows which Discord message carl's line is, the name links to it.
            hub._discord_for_hub[answer["id"]] = 4242
            self.native.store.create(player, "general", "@carl_dc yes", "g2", answer["id"])
            await asyncio.sleep(1.3)
            task.cancel()
        asyncio.run(scenario())
        self.assertEqual(sent, ["-# \u21aa **carl\\_dc** \u00b7 me\nsame",
                                "-# \u21aa [carl\\_dc](https://discord.com/channels/10/20/4242) \u00b7 me\n@carl_dc yes"])

    def test_a_picture_from_the_game_reaches_every_server_from_where_its_player_is(self):
        alice = "minecraft:466a0fbd7b87431cab58c1887f577deb"
        self.native.home = self.first["instance"]
        self.native.presence.seen(self.second["instance"], ["466a0fbd7b87431cab58c1887f577deb"])
        sent = self.native.from_upload(alice, "Alice", "sunset [img:ab12.png:640x360]")
        self.assertEqual((sent["origin"], sent["subject"]), (self.second["instance"], alice))
        self.assertEqual(self.due()["sunset [img:ab12.png:640x360]"], {self.first["instance"], self.second["instance"]})
        # Nobody's roster has her: said on the hub's own server.
        self.native.presence.seen(self.second["instance"], [])
        self.assertEqual(self.native.from_upload(alice, "Alice", "again")["origin"], self.first["instance"])

    def test_discord_is_listed_as_a_place_lines_come_from(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        self.native.discord_bridge = True
        application = FastAPI()
        application.include_router(self.native.community_router)
        servers = TestClient(application).get("/v2/community/servers").json()["servers"]
        self.assertIn({"instance": "discord", "name": "discord", "color": "blue", "label": "dc"}, servers)


if __name__ == "__main__":
    unittest.main()
