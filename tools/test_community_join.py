"""A second Minecraft server joining the hub's community, against a real W4VE.

The operator of the hub's server asks W4VE for a code; the new server posts
it to `/v2/community/join` and gets back the identity file its companion mod
reads. What is checked: the file is complete and never cached, the new
server's players are vouched for, chat is routed to it right away, and a
code works once, with refusals that say why.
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
from identity import Authority  # noqa: E402
from w4ve_client import W4VE, Denied as SdkDenied  # noqa: E402
from hub.native import NativeChat  # noqa: E402
from test_authority_integration import signed  # noqa: E402

RESOURCES = [{"id": "channel:global", "name": "Global", "operations": ["read", "send", "react"]}]


class JoiningTheCommunity(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        operator = Path(self.temp.name) / "operator"
        self.local = Authority(operator / "w4ve/identity/authority.sqlite3")
        self.first = self.local.provision_binding("wavechat-server", "wavechat", RESOURCES)
        self.local.name_instance(self.first["community"], self.first["instance"], "smp")
        self.api = api.Api(operator, address="127.0.0.1:0")
        ok, message = self.api.start()
        self.assertTrue(ok, message)
        self.addCleanup(self.api.stop)
        address = "127.0.0.1:%d" % self.api.httpd.server_address[1]
        service = W4VE(address=address, token=self.api.tokens.issue("wavechat", "identity"))
        self.native = NativeChat(service, self.first["community"], Path(self.temp.name) / "chat.sqlite3",
                                 (SdkDenied,))
        self.native.channels = [("global", "Global")]
        self.native.public_url = "https://hub.example"
        self.native.bind_instance(self.first["instance"])
        application = FastAPI()
        application.include_router(self.native.community_router)
        self.http = TestClient(application)

    def invite(self, name="cmp"):
        return self.local.invite_server("wavechat-server", name)["code"]

    def bound(self):
        with self.native.store._db() as db:
            return sorted(row["target"] for row in db.execute("SELECT target FROM core_bindings"))

    def test_the_answer_is_the_file_the_companion_reads(self):
        reply = self.http.post("/v2/community/join", json={"code": self.invite()})
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(reply.headers["cache-control"], "no-store")
        answer = reply.json()
        identity = answer["identity"]
        self.assertEqual(answer["name"], "cmp")
        self.assertEqual(answer["companion"], "https://hub.example/dl/latest.json")
        self.assertEqual(answer["channel"], "global")
        self.assertEqual({key: identity[key] for key in ("schema", "owner", "audience", "community", "public_url")},
                         {"schema": 1, "owner": "wavechat-server", "audience": "wavechat",
                          "community": self.first["community"], "public_url": "https://hub.example"})
        self.assertNotEqual(identity["instance"], self.first["instance"])
        actor = self.native.authority.exchange(signed(identity["secret"], community=identity["community"],
                                                      instance=identity["instance"]))
        self.assertEqual(actor.community, self.first["community"])

    def test_chat_reaches_the_new_server_without_a_restart(self):
        instance = self.http.post("/v2/community/join", json={"code": self.invite()}).json()["identity"]["instance"]
        self.assertEqual(self.bound(), sorted([self.first["instance"], instance]))
        servers = self.http.get("/v2/community/servers").json()["servers"]
        self.assertEqual([(row["name"], row["label"], row["color"]) for row in servers],
                         [("cmp", "cmp", "light_purple"), ("smp", "smp", "aqua")])

    def test_a_restart_binds_servers_that_joined_meanwhile(self):
        joined = self.local.join_server(self.invite())
        self.assertNotIn(joined["instance"], self.bound())
        self.native.bind_community()
        self.assertIn(joined["instance"], self.bound())
        self.assertEqual(self.native.servers[joined["instance"]], "cmp")

    def test_a_code_works_once_and_refusals_say_why(self):
        code = self.invite()
        self.assertEqual(self.http.post("/v2/community/join", json={"code": code.lower()}).status_code, 200)
        again = self.http.post("/v2/community/join", json={"code": code})
        self.assertEqual(again.status_code, 403)
        self.assertIn("already used", again.json()["detail"])
        typo = self.http.post("/v2/community/join", json={"code": "W4-123"})
        self.assertEqual(typo.status_code, 400)
        self.assertIn("W4-", typo.json()["detail"])

    def test_a_taken_name_is_a_conflict(self):
        first, second = self.invite(), self.invite()
        self.http.post("/v2/community/join", json={"code": first})
        reply = self.http.post("/v2/community/join", json={"code": second})
        self.assertEqual(reply.status_code, 409)
        self.assertIn("already has that name", reply.json()["detail"])

    def test_guessing_is_answered_with_429(self):
        for _ in range(Authority.INVITE_ATTEMPTS):
            self.http.post("/v2/community/join", json={"code": "W4-AAAA-AAAA"})
        self.assertEqual(self.http.post("/v2/community/join", json={"code": self.invite()}).status_code, 429)

    def test_an_unpaired_hub_says_so(self):
        self.native.channels = []
        reply = self.http.post("/v2/community/join", json={"code": self.invite()})
        self.assertEqual(reply.status_code, 503)


if __name__ == "__main__":
    unittest.main()
