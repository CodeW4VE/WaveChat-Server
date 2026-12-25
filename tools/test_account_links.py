"""Linking Minecraft and Discord accounts through the hub, against a real W4VE.

The game half goes through `/v2/link` with a player session the paired server
vouched for; the Discord half goes through what `/link` answers in Discord. The
two meet in W4VE, so these run against its real API rather than imitations of
it. What a person reads is checked too: the code, what to type next, and that
a refusal says why.
"""
from pathlib import Path
import sys
import tempfile
import unittest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
W4VE_ROOT = ROOT.parent / "w4ve"
sys.path[:0] = [str(ROOT), str(W4VE_ROOT), str(W4VE_ROOT / "sdk/client"), str(Path(__file__).parent)]
import api  # noqa: E402
from w4ve_client import W4VE, Denied as SdkDenied  # noqa: E402
from hub.authority_client import AuthorityClient, AuthorityUnavailable, LinkThrottled  # noqa: E402
from hub.link_api import create_router  # noqa: E402
from hub.link_commands import link_answer, replaced_notices, unlink_answer  # noqa: E402
from test_authority_integration import signed  # noqa: E402

BOB = "0f1e2d3c4b5a69788796a5b4c3d2e1f0"


class LinksThroughTheHub(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.api = api.Api(Path(self.temp.name) / "operator", address="127.0.0.1:0")
        ok, message = self.api.start()
        self.assertTrue(ok, message)
        self.addCleanup(self.api.stop)
        address = "127.0.0.1:%d" % self.api.httpd.server_address[1]
        admin = W4VE(address=address, token=self.api.tokens.issue("operator", "admin"))
        service = W4VE(address=address, token=self.api.tokens.issue("wavechat", "identity"))
        self.secret = admin.call("POST", "/v1/identity/instances",
                                 {"community": "alpha", "instance": "smp"})["secret"]
        self.links = AuthorityClient(service, "alpha", denied_errors=(SdkDenied,))
        application = FastAPI()
        application.include_router(create_router(self.links))
        self.http = TestClient(application)

    def player(self, uuid="466a0fbd7b87431cab58c1887f577deb", name="Alice"):
        actor = self.links.exchange(signed(self.secret, player=uuid, name=name))
        return {"Authorization": "Bearer " + actor.credential}

    # ---------------------------------------------------------- the game side

    def test_game_code_then_discord_command_links_them(self):
        headers = self.player()
        code = self.http.post("/v2/link/code", headers=headers).json()["code"]
        answer = link_answer(self.links, "123456789", "alice_dc", code)
        self.assertIn("**Alice**", answer)
        status = self.http.get("/v2/link/status", headers=headers).json()
        self.assertTrue(status["linked"])
        self.assertEqual(status["discord_name"], "alice_dc")

    def test_discord_code_then_game_confirm_links_them(self):
        answer = link_answer(self.links, "123456789", "alice_dc")
        code = answer.split("**")[1]
        self.assertRegex(code, r"^[2-9A-Z]{3}-[2-9A-Z]{3}$")
        self.assertIn("/link " + code, answer)
        reply = self.http.post("/v2/link/confirm", headers=self.player(), json={"code": code})
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(reply.json()["discord_id"], "123456789")

    def test_removing_from_the_game(self):
        headers = self.player()
        link_answer(self.links, "1", "x", self.http.post("/v2/link/code", headers=headers).json()["code"])
        self.assertTrue(self.http.post("/v2/link/remove", headers=headers).json()["removed"])
        self.assertFalse(self.http.get("/v2/link/status", headers=headers).json()["linked"])

    def test_no_session_no_link(self):
        self.assertEqual(self.http.post("/v2/link/code").status_code, 401)
        bad = {"Authorization": "Bearer not-a-session"}
        self.assertEqual(self.http.post("/v2/link/code", headers=bad).status_code, 403)

    def test_a_wrong_code_in_game_says_so_and_guessing_stops(self):
        headers = self.player()
        for _ in range(5):
            reply = self.http.post("/v2/link/confirm", headers=headers, json={"code": "AAA-AAA"})
            self.assertEqual(reply.status_code, 403)
            self.assertIn("not valid or has expired", reply.json()["detail"])
        self.assertEqual(self.http.post("/v2/link/confirm", headers=headers,
                                        json={"code": "AAA-AAA"}).status_code, 429)

    def test_a_typo_is_explained_and_does_not_spend_a_try(self):
        headers = self.player()
        for typo in ("nope", "4K7-29", "4K7-29PX", "OOO-III"):
            reply = self.http.post("/v2/link/confirm", headers=headers, json={"code": typo})
            self.assertEqual(reply.status_code, 400)
            self.assertIn("six letters and numbers", reply.json()["detail"])
        for _ in range(3):
            self.assertIn("six letters", link_answer(self.links, "1", "x", "nope"))
        code = link_answer(self.links, "1", "x").split("**")[1]
        self.assertEqual(self.http.post("/v2/link/confirm", headers=headers,
                                        json={"code": code.lower()}).status_code, 200)

    def test_a_request_cannot_name_somebody_else(self):
        reply = self.http.post("/v2/link/code", headers=self.player(), json={"uuid": BOB})
        self.assertEqual(reply.status_code, 400)

    # ------------------------------------------------------- the Discord side

    def test_discord_answers_are_ephemeral_texts_that_say_what_next(self):
        self.assertIn("not valid or has expired", link_answer(self.links, "1", "x", "AAA-AAA"))
        self.assertIn("six letters", link_answer(self.links, "1", "x", "nope"))
        self.assertIn("not linked", unlink_answer(self.links, "1"))

    def test_linking_again_from_discord_says_what_it_replaces(self):
        link_answer(self.links, "1", "x", self.http.post("/v2/link/code", headers=self.player()).json()["code"])
        self.assertIn("You are linked to **Alice**", link_answer(self.links, "1", "x"))

    def test_the_discord_account_that_lost_a_link_is_told(self):
        heard = []
        self.links.link_listeners.append(heard.append)
        code = lambda: self.http.post("/v2/link/code", headers=self.player()).json()["code"]  # noqa: E731
        link_answer(self.links, "1", "first", code())
        self.assertEqual(heard, [])
        answer = link_answer(self.links, "2", "second", code())
        self.assertIn("**Alice** was linked to another Discord account before", answer)
        self.assertEqual(len(heard), 1)
        notices = replaced_notices(heard[0])
        self.assertEqual([who for who, _ in notices], ["1"])
        self.assertIn("**Alice**", notices[0][1])
        # Moving your own Discord account to another player: you are told in
        # the answer, nobody else hears about it.
        answer = link_answer(self.links, "2", "second",
                             self.http.post("/v2/link/code", headers=self.player(BOB, "Bob")).json()["code"])
        self.assertIn("replaces your old link to **Alice**", answer)
        self.assertEqual(replaced_notices(heard[1]), [])
        # From the game side too.
        fresh = link_answer(self.links, "3", "third").split("**")[1]
        reply = self.http.post("/v2/link/confirm", headers=self.player(BOB, "Bob"), json={"code": fresh})
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual([who for who, _ in replaced_notices(heard[2])], ["2"])

    def test_lookup_for_mentions_and_permissions(self):
        link_answer(self.links, "1", "alice_dc",
                    self.http.post("/v2/link/code", headers=self.player()).json()["code"])
        link_answer(self.links, "2", "bob_dc",
                    self.http.post("/v2/link/code", headers=self.player(BOB, "Bob")).json()["code"])
        rows = self.links.links(discord_ids=["1", "2"])
        self.assertEqual(sorted(row["minecraft_name"] for row in rows), ["Alice", "Bob"])


class WhenW4VEIsNotThere(unittest.TestCase):
    """Fail closed and say it in words, never pretend a link happened."""

    class Gone:
        def identity_health(self):
            raise ConnectionError("down")

    class Old:
        def identity_health(self):
            return {"ok": True, "service": "identity", "schema": 1, "capabilities": {}}

    def test_unavailable_is_said_in_discord(self):
        links = AuthorityClient(self.Gone(), "alpha")
        self.assertIn("not available right now", link_answer(links, "1", "x", "ABC-DEF"))

    def test_an_old_w4ve_without_links_is_refused(self):
        links = AuthorityClient(self.Old(), "alpha")
        with self.assertRaises(AuthorityUnavailable):
            links.discord_link_code("1", "x")

    def test_throttling_comes_through_as_its_own_answer(self):
        class Busy:
            def identity_health(self):
                return {"capabilities": {"account_links": 1}}

            def identity_discord_link_confirm(self, *args):
                error = Exception("slow down")
                error.status = 429
                raise error
        self.assertIn("Too many wrong codes", link_answer(AuthorityClient(Busy(), "alpha"), "1", "x", "ABC-DEF"))
        with self.assertRaises(LinkThrottled):
            AuthorityClient(Busy(), "alpha").discord_link_confirm("ABC-DEF", "1", "x")


class TheDiscordCommands(unittest.TestCase):
    """How /link answers in Discord, with discord.py stood in for.

    Found by review: no defer meant a slow W4VE made a finished link look
    failed, and a bot invited to a second Discord server changed the first
    community's links from there.
    """

    def tree(self, home):
        import types
        from unittest import mock
        commands = {}

        class Tree:
            def __init__(self, client):
                pass

            def command(self, name, description):
                def register(function):
                    commands[name] = function
                    return function
                return register

        app_commands = types.SimpleNamespace(CommandTree=Tree, describe=lambda **_: (lambda f: f))
        fake = types.SimpleNamespace(app_commands=app_commands, Interaction=object)
        with mock.patch.dict(sys.modules, {"discord": fake, "discord.app_commands": app_commands}):
            from hub import link_commands
            link_commands.install(None, object(), home=lambda: home)
        return commands

    def interaction(self, guild_id):
        import types
        said = []

        class Response:
            async def send_message(self, text, ephemeral):
                said.append(("sent", text, ephemeral))

            async def defer(self, ephemeral, thinking):
                said.append(("deferred", ephemeral))

        async def edit(content):
            said.append(("edited", content))
        user = types.SimpleNamespace(id=1, display_name="ali", name="ali")
        return types.SimpleNamespace(guild_id=guild_id, user=user, response=Response(),
                                     edit_original_response=edit), said

    def test_the_answer_is_deferred_then_edited(self):
        import asyncio
        import types
        from unittest import mock
        from hub import link_commands
        commands = self.tree(types.SimpleNamespace(id=5, name="Mine"))
        interaction, said = self.interaction(5)
        with mock.patch.object(link_commands, "unlink_answer", lambda authority, who: "done"):
            asyncio.run(commands["unlink"](interaction))
        self.assertEqual(said, [("deferred", True), ("edited", "done")])

    def test_another_discord_server_is_told_where_to_go(self):
        import asyncio
        import types
        from unittest import mock
        from hub import link_commands
        commands = self.tree(types.SimpleNamespace(id=5, name="Mine"))
        interaction, said = self.interaction(9)
        with mock.patch.object(link_commands, "unlink_answer") as unlink:
            asyncio.run(commands["unlink"](interaction))
        unlink.assert_not_called()
        self.assertEqual(said[0][0], "sent")
        self.assertIn("**Mine**", said[0][1])


if __name__ == "__main__":
    unittest.main()
