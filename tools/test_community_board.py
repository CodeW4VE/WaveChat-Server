"""The community board: who is on each server, as that server's W4VE says it.

Against a real W4VE authority. What is checked: a server reports its list
with its own instance session and every server of the community can read the
board; the board knows which server is asking; a server that stopped reporting
is unknown (None), not empty; a list that is not a list of players is refused;
and nobody without an instance session reads or writes anything.
"""
import base64
import hashlib
import hmac
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
import uuid
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
W4VE_ROOT = ROOT.parent / "w4ve"
sys.path[:0] = [str(ROOT), str(W4VE_ROOT), str(W4VE_ROOT / "sdk/client")]
import api  # noqa: E402
from identity import Authority  # noqa: E402
from w4ve_client import W4VE, Denied as SdkDenied  # noqa: E402
from hub import presence  # noqa: E402
from hub.native import NativeChat  # noqa: E402

RESOURCES = [{"id": "channel:global", "name": "Global", "operations": ["read", "send", "react"]}]
ALICE = {"uuid": "466a0fbd7b87431cab58c1887f577deb", "name": "Alice", "bot": False}
BOT = {"uuid": "", "name": "bot_digsort", "bot": True}      # Carpet bots print no uuid


def instance_proof(secret, community, instance):
    now = int(time.time())
    payload = {"community": community, "instance": instance, "audience": "wavechat",
               "issued": now, "expires": now + 120, "nonce": uuid.uuid4().hex}

    def b64(data):
        return base64.urlsafe_b64encode(data).decode().rstrip("=")
    body = "w4ve-instance1." + b64(json.dumps(payload, separators=(",", ":")).encode())
    return body + "." + b64(hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest())


class TheBoard(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        operator = Path(self.temp.name) / "operator"
        self.local = Authority(operator / "w4ve/identity/authority.sqlite3")
        self.smp = self.local.provision_binding("wavechat-server", "wavechat", RESOURCES)
        self.community = self.smp["community"]
        self.local.name_instance(self.community, self.smp["instance"], "smp")
        self.cmp = self.local.join_server(self.local.invite_server("wavechat-server", "cmp")["code"])
        self.api = api.Api(operator, address="127.0.0.1:0")
        ok, message = self.api.start()
        self.assertTrue(ok, message)
        self.addCleanup(self.api.stop)
        address = "127.0.0.1:%d" % self.api.httpd.server_address[1]
        service = W4VE(address=address, token=self.api.tokens.issue("wavechat", "identity"))
        self.native = NativeChat(service, self.community, Path(self.temp.name) / "chat.sqlite3", (SdkDenied,))
        self.native.channels = [("global", "Global")]
        self.native.public_url = "https://hub.example"
        application = FastAPI()
        application.include_router(self.native.community_router)
        self.http = TestClient(application)

    def session(self, server):
        bound, _expires = self.native.authority.exchange_instance(
            instance_proof(server["secret"], self.community, server["instance"]))
        return {"Authorization": "Bearer " + bound.credential}

    def board(self, server):
        reply = self.http.get("/v2/community/board", headers=self.session(server))
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(reply.headers["cache-control"], "no-store")
        return reply.json()

    def test_a_report_shows_on_every_server_of_the_community(self):
        reply = self.http.post("/v2/community/presence", headers=self.session(self.smp),
                               json={"players": [ALICE, BOT]})
        self.assertEqual(reply.status_code, 200, reply.text)
        for asking in (self.smp, self.cmp):
            board = self.board(asking)
            self.assertEqual(board["you"], asking["instance"])
            rows = {row["name"]: row for row in board["servers"]}
            self.assertEqual(set(rows), {"smp", "cmp"})
            self.assertEqual(rows["smp"]["players"], [ALICE, BOT])
            self.assertEqual(rows["smp"]["instance"], self.smp["instance"])
            self.assertTrue(rows["smp"]["color"] and rows["smp"]["label"])

    def test_a_server_that_never_said_is_unknown_and_an_empty_one_is_empty(self):
        self.http.post("/v2/community/presence", headers=self.session(self.cmp), json={"players": []})
        rows = {row["name"]: row["players"] for row in self.board(self.smp)["servers"]}
        self.assertEqual(rows, {"smp": None, "cmp": []})

    def test_a_server_that_went_quiet_becomes_unknown(self):
        now = [1000.0]
        self.native.presence.clock = lambda: now[0]
        self.http.post("/v2/community/presence", headers=self.session(self.smp), json={"players": [ALICE]})
        now[0] += presence.BOARD_FRESH + 1
        rows = {row["name"]: row["players"] for row in self.board(self.cmp)["servers"]}
        self.assertIsNone(rows["smp"])

    def test_the_latest_report_replaces_the_list(self):
        headers = self.session(self.smp)
        self.http.post("/v2/community/presence", headers=headers, json={"players": [ALICE, BOT]})
        self.http.post("/v2/community/presence", headers=headers, json={"players": [BOT]})
        rows = {row["name"]: row["players"] for row in self.board(self.cmp)["servers"]}
        self.assertEqual(rows["smp"], [BOT])

    def test_what_is_not_a_list_of_players_is_refused(self):
        headers = self.session(self.smp)
        for players in ([{"uuid": ALICE["uuid"], "name": "Alice"}],             # no bot flag
                        [dict(ALICE, bot="no")],                                # not a boolean
                        [dict(ALICE, name="has space")],
                        [dict(ALICE, uuid="not-a-uuid")],
                        [ALICE, dict(BOT, uuid=ALICE["uuid"])],                 # same uuid twice
                        [ALICE, dict(ALICE, uuid="")],                          # same name twice
                        [dict(ALICE, uuid="%032x" % n, name="p%d" % n) for n in range(presence.BOARD_LIMIT + 1)],
                        "Alice"):
            reply = self.http.post("/v2/community/presence", headers=headers, json={"players": players})
            self.assertEqual(reply.status_code, 400, players)
        reply = self.http.post("/v2/community/presence", headers=headers, json={"players": [], "extra": 1})
        self.assertEqual(reply.status_code, 400)
        self.assertIsNone({row["name"]: row["players"] for row in self.board(self.cmp)["servers"]}["smp"])

    def test_nobody_without_an_instance_session_reads_or_writes(self):
        for headers in ({}, {"Authorization": "Bearer made-up"}, {"Authorization": "Basic x"}):
            self.assertEqual(self.http.get("/v2/community/board", headers=headers).status_code, 401)
            self.assertEqual(self.http.post("/v2/community/presence", headers=headers,
                                            json={"players": [ALICE]}).status_code, 401)
        self.assertIsNone(self.native.presence.board(self.smp["instance"]))

    def test_a_disabled_server_drops_off_the_board(self):
        self.http.post("/v2/community/presence", headers=self.session(self.cmp), json={"players": [ALICE]})
        headers = self.session(self.smp)
        self.local.register_instance(self.community, self.cmp["instance"], enabled=False)
        rows = {row["name"] for row in self.http.get("/v2/community/board", headers=headers).json()["servers"]}
        self.assertEqual(rows, {"smp"})


if __name__ == "__main__":
    unittest.main()
