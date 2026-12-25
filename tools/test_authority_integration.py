"""Real W4VE HTTP/SDK and native store, with isolated paired-issuer fixtures."""
import base64
from dataclasses import replace
import hashlib
import importlib
import hmac
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace
import uuid
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
W4VE_ROOT = ROOT.parent / "w4ve"
sys.path[:0] = [str(ROOT), str(W4VE_ROOT), str(W4VE_ROOT / "sdk/client")]
import api
from w4ve_client import W4VE, Denied as SdkDenied
from hub.authority_client import AuthorityClient, AuthorityUnavailable
from hub.core_store import CoreStore, Denied
from hub.core_api import create_router
from hub.native import NativeChat, from_config


def signed(secret, community="alpha", player="466a0fbd7b87431cab58c1887f577deb", name="Alice", instance="smp", connection=""):
    now = int(time.time())
    payload = {"community": community, "instance": instance, "audience": "wavechat", "uuid": player,
               "name": name, "connection": connection, "issued": now, "expires": now + 120, "nonce": uuid.uuid4().hex}
    def b64(data):
        return base64.urlsafe_b64encode(data).decode().rstrip("=")
    body = "w4ve1." + b64(json.dumps(payload, separators=(",", ":")).encode())
    return body + "." + b64(hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest())


def instance_signed(secret, instance="smp"):
    now = int(time.time())
    payload = {"community": "alpha", "instance": instance, "audience": "wavechat",
               "issued": now, "expires": now + 120, "nonce": uuid.uuid4().hex}
    def b64(data):
        return base64.urlsafe_b64encode(data).decode().rstrip("=")
    body = "w4ve-instance1." + b64(json.dumps(payload, separators=(",", ":")).encode())
    return body + "." + b64(hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest())


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name)
        self.api = api.Api(self.work / "operator", address="127.0.0.1:0")
        ok, message = self.api.start()
        self.assertTrue(ok, message)
        self.addCleanup(self.api.stop)
        address = "127.0.0.1:%d" % self.api.httpd.server_address[1]
        self.admin = W4VE(address=address, token=self.api.tokens.issue("operator", "admin"))
        self.service = W4VE(address=address, token=self.api.tokens.issue("wavechat", "identity"))
        self.adapter = AuthorityClient(self.service, "alpha", denied_errors=(SdkDenied,))
        self.secret = self.control("instances", community="alpha", instance="smp")["secret"]
        self.actor = self.adapter.exchange(signed(self.secret))
        self.store = CoreStore(self.work / "messages.db", "alpha", self.adapter.authorize, self.adapter.revision)
        self.store.configure_channel("general", "General")
        self.store.configure_channel("private", "Private")
        application = FastAPI()
        application.include_router(create_router(self.store, self.adapter))
        self.http = TestClient(application)
        self.headers = {"Authorization": "Bearer " + self.actor.credential}

    def control(self, operation, **body):
        return self.admin.call("POST", "/v1/identity/" + operation, body)

    def grant(self, operations, subject="*", channel="general"):
        self.control("grants", community="alpha", audience="wavechat", resource="channel:" + channel,
                     subject=subject, operations=operations)

    def test_editable_self_profile_is_separate_from_verified_identity(self):
        self.assertEqual(self.http.get('/v2/chat/profile').status_code, 401)
        self.assertEqual(self.http.get('/v2/chat/profile', headers=self.headers).status_code, 403)
        health = self.service.identity_health()
        for value in (None, True, 1.0, '1', 2):
            with patch.object(self.service, 'identity_health', return_value={**health,
                    'capabilities': {**health['capabilities'], 'editable_profiles': value}}):
                self.assertEqual(self.adapter.bind(self.actor.credential), self.actor)
                self.assertEqual(self.http.get('/v2/chat/profile', headers=self.headers).status_code, 503)
        self.control('grants', community='alpha', audience='wavechat', resource='profile:self',
                     subject='*', operations=['profile.read', 'profile.edit'])
        first = self.http.get('/v2/chat/profile', headers=self.headers)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()['revision'], 0)
        data = {'display_name': 'Community alias', 'bio': 'Profile text', 'revision': 0}
        updated = self.http.post('/v2/chat/profile', headers=self.headers, json=data)
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()['account_name'], 'Alice')
        self.assertEqual(updated.json()['subject'], self.actor.subject)
        self.assertEqual(self.http.post('/v2/chat/profile', headers=self.headers, json=data).status_code, 409)
        self.assertEqual(self.http.post('/v2/chat/profile', headers=self.headers,
            json={**data, 'subject': 'minecraft:' + 'b' * 32}).status_code, 400)
        self.assertEqual(self.http.post('/v2/chat/profile', headers=self.headers,
            json={**data, 'display_name': '\\u202e' * 100}).status_code, 400)
        self.control('grants', community='alpha', audience='wavechat', resource='profile:self', subject='*', operations=[])
        self.assertEqual(self.http.get('/v2/chat/profile', headers=self.headers).status_code, 403)

    def test_history_http_requires_current_read_grant_and_generation(self):
        self.assertEqual(self.http.get("/v2/chat/history?channel=general").status_code, 401)
        self.assertEqual(self.http.get("/v2/chat/history?channel=general", headers=self.headers).status_code, 403)
        self.grant(["chat.read", "chat.publish", "chat.delete"])
        message = self.store.create(self.actor, "general", "history HTTP", "history-http")
        first = self.http.get("/v2/chat/history?channel=general", headers=self.headers)
        self.assertEqual(first.status_code, 200, first.text)
        page = first.json()
        self.assertEqual([m["id"] for m in page["messages"]], [message["id"]])
        self.assertEqual(self.http.get("/v2/chat/history", headers=self.headers,
            params={"channel": "general", "before": message["sequence"]}).status_code, 409)
        self.control("block", community="alpha", subject=self.actor.subject, blocked=True)
        revoked = self.http.get("/v2/chat/history", headers=self.headers,
            params={"channel": "general", "before": message["sequence"], "generation": page["generation"]})
        self.assertEqual(revoked.status_code, 401)
        self.assertNotIn("history HTTP", revoked.text)

    def test_verified_actor_can_publish_only_after_explicit_grant(self):
        with self.assertRaises(Denied):
            self.store.create(self.actor, "general", "hello", "first")
        self.grant(["chat.read", "chat.publish"])
        result = self.store.create(self.actor, "general", "hello", "first")
        self.assertEqual(result["subject"], "minecraft:466a0fbd7b87431cab58c1887f577deb")
        self.assertNotIn(self.actor.credential, json.dumps(result))
        self.assertNotIn(self.actor.credential, repr(self.actor))
        self.assertEqual(result["provenance"], {"kind": "native"})
        forged = self.http.post("/v2/chat/messages", headers=self.headers, json={
            "channel": "general", "body": "forged capture", "nonce": "forged-provenance",
            "provenance": {"kind": "game-capture", "boot": "a" * 32, "event": "b" * 32}})
        self.assertEqual(forged.status_code, 400)
        with self.assertRaises(Denied):
            self.store.create(self.actor, "private", "forbidden", "private")

    def test_transport_role_and_live_roster_are_separate_from_player_session(self):
        self.grant(["chat.read", "chat.publish"])
        self.store.configure_binding("minecraft:smp", "general", "smp", ["created"])
        self.store.create(self.actor, "general", "native transport", "transport")
        session = self.http.post("/v2/chat/transport/session", json={"proof": instance_signed(self.secret)})
        self.assertEqual(session.status_code, 200, session.text)
        headers = {"Authorization": "Bearer " + session.json()["token"]}
        self.assertNotIn("subject", session.json())
        roster = [self.actor.subject.removeprefix("minecraft:")]
        def claim():
            return self.http.post("/v2/chat/transport/claim", headers=headers, json={"players": roster})
        self.assertEqual(claim().json(), {"deliveries": []})
        self.control("instance-resources", community="alpha", instance="smp", audience="wavechat",
                     resources=["channel:general"])
        claimed = claim()
        self.assertEqual(claimed.status_code, 200, claimed.text)
        delivery, = claimed.json()["deliveries"]
        self.assertEqual(delivery["players"], roster)
        self.assertEqual(delivery["payload"]["body"], "native transport")
        self.assertEqual(claim().json(), {"deliveries": []})
        validation = {"id": delivery["id"], "lease": delivery["lease"]}
        self.assertEqual(self.http.post("/v2/chat/transport/validate", headers=headers,
                                       json=validation).json(), {"players": roster})
        self.control("block", community="alpha", subject=self.actor.subject, blocked=True)
        self.assertEqual(self.http.post("/v2/chat/transport/validate", headers=headers,
                                       json=validation).json(), {"players": []})
        receipt = {**validation, "players": roster}
        for _ in range(2):
            self.assertEqual(self.http.post("/v2/chat/transport/receipt", headers=headers,
                                           json=receipt).json(), {"acknowledged": True})
        self.assertEqual(self.http.get("/v2/chat/events", headers=headers).status_code, 401)
        self.assertEqual(self.http.post("/v2/chat/transport/claim", headers=self.headers,
                                       json={"players": roster}).status_code, 401)
        self.assertEqual(self.http.post("/v2/chat/transport/session",
                                       json={"proof": signed(self.secret)}).status_code, 401)

    def test_capture_requires_matching_paired_instance_and_never_accepts_player_delivery_flags(self):
        self.grant(["chat.read", "chat.publish"])
        self.store.configure_binding("minecraft:smp", "general", "smp", ["created"])
        self.store.configure_binding("minecraft:creative", "general", "creative", ["created"])
        worker, _ = self.adapter.exchange_instance(instance_signed(self.secret))
        headers = {"Authorization": "Bearer " + worker.credential}
        self.control("instance-resources", community="alpha", instance="smp", audience="wavechat",
                     resources=["channel:general"])
        body = {"proof": signed(self.secret), "channel": "general", "body": "already in game", "nonce": "capture"}
        response = self.http.post("/v2/chat/transport/capture", headers=headers, json=body)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([item["target"] for item in self.store.pending()], ["creative"])
        secret = self.control("instances", community="alpha", instance="creative")["secret"]
        bad = {**body, "proof": signed(secret, instance="creative"), "nonce": "forged"}
        self.assertEqual(self.http.post("/v2/chat/transport/capture", headers=headers, json=bad).status_code, 403)
        self.assertEqual(self.http.post("/v2/chat/transport/capture", headers=self.headers, json=body).status_code, 401)
        self.assertEqual(self.http.post("/v2/chat/messages", headers=self.headers, json={
            "channel": "general", "body": "web", "nonce": "web", "already_delivered": True}).status_code, 400)

    def test_live_http_delivery_does_not_replay_after_read_access_was_restored(self):
        self.grant(["chat.read", "chat.publish"])
        self.store.configure_binding("minecraft:smp", "general", "smp", ["created"], delivery_mode="live", delivery_ttl=30)
        self.control("instance-resources", community="alpha", instance="smp", audience="wavechat",
                     resources=["channel:general"])
        message = self.store.create(self.actor, "general", "live", "live")
        worker, _ = self.adapter.exchange_instance(instance_signed(self.secret))
        headers = {"Authorization": "Bearer " + worker.credential}
        roster = {"players": [self.actor.subject.removeprefix("minecraft:")]}
        self.grant([])
        response = self.http.post("/v2/chat/transport/claim", headers=headers, json=roster)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"deliveries": []})
        self.grant(["chat.read", "chat.publish"])
        self.assertEqual(self.http.post("/v2/chat/transport/claim", headers=headers, json=roster).json(), {"deliveries": []})
        self.assertEqual(self.http.get("/v2/chat/messages/" + message["id"], headers=self.headers).status_code, 200)

    def test_filter_http_lifecycle_is_bound_to_player_and_receiving_instance(self):
        route = "/v2/chat/filters"
        self.assertEqual(self.http.get(route).status_code, 401)
        for origin, mode in (("creative", "session"), ("discord", "forever")):
            response = self.http.post(route, headers=self.headers, json={"origin": origin, "mode": mode})
            self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(self.http.get(route, headers=self.headers).json()["filters"]), 2)
        worker, _ = self.adapter.exchange_instance(instance_signed(self.secret))
        headers = {"Authorization": "Bearer " + worker.credential}
        self.assertEqual(self.http.get(route, headers=headers).status_code, 401)
        self.assertEqual(self.http.post("/v2/chat/transport/leave", headers=self.headers,
                                       json={"player": self.actor.subject.removeprefix("minecraft:")}).status_code, 401)
        result = self.http.post("/v2/chat/transport/leave", headers=headers,
                                json={"player": self.actor.subject.removeprefix("minecraft:")})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(self.http.get(route, headers=self.headers).json(), {"filters": [{"origin": "discord", "permanent": True}]})
        self.http.post(route, headers=self.headers, json={"origin": "creative", "mode": "session"})
        self.assertEqual(self.http.post("/v2/chat/transport/start", headers=headers, json={}).status_code, 200)
        self.assertEqual(len(self.http.get(route, headers=self.headers).json()["filters"]), 1)

    def test_connection_context_is_verified_and_old_leave_preserves_new_filter(self):
        first = self.adapter.exchange(signed(self.secret, connection="a" * 32))
        second = self.adapter.exchange(signed(self.secret, connection="b" * 32))
        first_headers = {"Authorization": "Bearer " + first.credential}
        second_headers = {"Authorization": "Bearer " + second.credential}
        route = "/v2/chat/filters"
        body = {"origin": "creative", "mode": "session"}
        self.assertEqual(self.http.post(route, headers=first_headers, json=body).status_code, 200)
        self.assertEqual(self.http.get(route, headers=second_headers).json(), {"filters": []})
        self.assertEqual(self.http.post(route, headers=second_headers, json=body).status_code, 200)
        worker, _ = self.adapter.exchange_instance(instance_signed(self.secret))
        headers = {"Authorization": "Bearer " + worker.credential}
        response = self.http.post("/v2/chat/transport/leave", headers=headers,
                                  json={"player": first.subject.removeprefix("minecraft:"), "connection": first.connection})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.http.get(route, headers=first_headers).json(), {"filters": []})
        self.assertEqual(self.http.get(route, headers=second_headers).json(), {"filters": [{"origin": "creative", "permanent": False}]})
        self.assertEqual(self.http.post(route, headers=first_headers, json={**body, "connection": second.connection}).status_code, 400)

    def test_context_roster_http_rejects_reconnected_recipient(self):
        self.grant(["chat.read", "chat.publish"])
        self.store.configure_binding("minecraft:smp", "general", "smp", ["created"], delivery_mode="live", delivery_ttl=30)
        self.control("instance-resources", community="alpha", instance="smp", audience="wavechat", resources=["channel:general"])
        self.store.create(self.actor, "general", "before reconnect", "context")
        worker, _ = self.adapter.exchange_instance(instance_signed(self.secret))
        headers = {"Authorization": "Bearer " + worker.credential}
        player = self.actor.subject.removeprefix("minecraft:")
        roster = {"players": [player], "contexts": {player: "a" * 32}}
        bad = self.http.post("/v2/chat/transport/claim", headers=headers, json={**roster, "contexts": {}})
        self.assertEqual(bad.status_code, 400)
        claimed = self.http.post("/v2/chat/transport/claim", headers=headers, json=roster)
        self.assertEqual(claimed.status_code, 200, claimed.text)
        delivery, = claimed.json()["deliveries"]
        self.assertEqual(delivery["contexts"], roster["contexts"])
        reference = {"id": delivery["id"], "lease": delivery["lease"]}
        self.assertEqual(self.http.post("/v2/chat/transport/validate", headers=headers, json=reference).status_code, 403)
        moved = self.http.post("/v2/chat/transport/validate", headers=headers,
                               json={**reference, "contexts": {player: "b" * 32}})
        self.assertEqual(moved.status_code, 200, moved.text)
        self.assertEqual(moved.json(), {"players": []})

    def test_channel_directory_hides_private_names_and_rechecks_permissions(self):
        self.grant(["chat.read", "chat.publish"])
        channels = self.http.get("/v2/chat/channels", headers=self.headers)
        self.assertEqual(channels.status_code, 200)
        self.assertEqual(channels.json(), {"channels": [{"id": "general", "name": "General", "publish": True, "moderate": False}]})
        self.assertNotIn("Private", channels.text)
        self.grant([])
        self.assertEqual(self.http.get("/v2/chat/channels", headers=self.headers).json(), {"channels": []})
        self.assertEqual(self.http.get("/v2/chat/channels").status_code, 401)

    def test_hub_bootstrap_discovery_and_live_dependency(self):
        import hub
        cfg = SimpleNamespace(NATIVE_CHAT_ENABLED=True, COMMUNITY="alpha",
                              IDENTITY_TOKEN=self.service.token,
                              IDENTITY_ADDRESS=self.service.address, ROOT=self.work,
                              CHAT_DB=self.work / "boot.db", UPLOAD_ENABLED=False,
                              DM_ENABLED=False, MUSIC_ENABLED=False, DISCORD_ENABLED=False,
                              TRANSLATION_ENABLED=False, PUBLIC_URL="https://chat.example.test",
                              capabilities=lambda: {"discord": False}, problems=lambda: [])
        with patch.dict(sys.modules, {"hub.config": cfg}), patch.object(hub, "config", cfg, create=True):
            previous = sys.modules.pop("hub.main", None)
            try:
                main = importlib.import_module("hub.main")
                http = TestClient(main.app)
                main.NATIVE.store.configure_channel("general", "General")
                self.grant(["chat.read", "chat.publish"])
                hello = http.get("/hello").json()
                self.assertTrue(hello["capabilities"]["native_chat"])
                self.assertEqual(hello["endpoints"]["chat"], "/v2/chat")
                self.assertTrue(http.get("/health").json()["ok"])
                self.assertEqual(http.get("/ready").status_code, 200)
                with patch.object(main.NATIVE.client, "identity_health", return_value={
                        "ok": True, "service": "identity", "schema": 1}):
                    readiness = http.get("/ready")
                    self.assertEqual(readiness.status_code, 503)
                    self.assertIn("update W4VE", readiness.json()["problems"][0])
                    self.assertEqual(http.get("/health").status_code, 200)
                self.assertEqual(http.get("/ready").status_code, 200)
                sent = http.post("/v2/chat/messages", headers=self.headers,
                                 json={"channel": "general", "body": "booted", "nonce": "boot"})
                self.assertEqual(sent.status_code, 200, sent.text)
                self.assertNotIn(self.service.token, json.dumps(hello))
                self.api.stop()
                hello = http.get("/hello").json()
                self.assertFalse(hello["capabilities"]["native_chat"])
                self.assertNotIn("chat", hello["endpoints"])
                health = http.get("/health")
                self.assertEqual(health.status_code, 200)  # liveness survives dependency failure
                self.assertFalse(health.json()["ok"])
                self.assertEqual(http.get("/ready").status_code, 503)
                self.assertEqual(http.get("/v2/chat/events", headers=self.headers).status_code, 503)
            finally:
                sys.modules.pop("hub.main", None)
                if previous is not None:
                    sys.modules["hub.main"] = previous

    def test_native_bootstrap_requires_explicit_configuration(self):
        cfg = SimpleNamespace(NATIVE_CHAT_ENABLED=False)
        self.assertIsNone(from_config(cfg)[0])
        cfg.NATIVE_CHAT_ENABLED = True
        cfg.COMMUNITY, cfg.IDENTITY_TOKEN = "alpha", ""
        self.assertIsNone(from_config(cfg)[0])
        native = NativeChat(self.service, "alpha", self.work / "probe.db", (SdkDenied,))
        self.assertTrue(native.status()["ready"])
        self.api.tokens.revoke("wavechat")
        self.assertFalse(native.status()["ready"])

    def test_old_identity_runtime_stops_existing_sessions_without_mutation(self):
        self.grant(["chat.read", "chat.publish"])
        native = NativeChat(self.service, "alpha", self.work / "compatibility.db", (SdkDenied,))
        old_health = {"ok": True, "service": "identity", "schema": 1}
        with patch.object(self.service, "identity_health", return_value=old_health), \
                patch.object(self.service, "identity_session") as session_call, \
                patch.object(self.service, "identity_instance_session") as instance_call:
            self.assertFalse(native.status()["ready"])
            self.assertIn("update W4VE", native.status()["problem"])
            for route in ("/v2/chat/session", "/v2/chat/transport/session"):
                response = self.http.post(route, json={"proof": "private-proof-must-not-be-logged"})
                self.assertEqual(response.status_code, 503, response.text)
                self.assertIn("update W4VE", response.json()["detail"])
                self.assertNotIn("private-proof", response.text)
            response = self.http.post("/v2/chat/messages", headers=self.headers,
                                      json={"channel": "general", "body": "refused", "nonce": "old-runtime"})
            self.assertEqual(response.status_code, 503, response.text)
            session_call.assert_not_called()
            instance_call.assert_not_called()
        # Compatibility recovers without a process restart or retained negative
        # cache, but the refused write must never appear later.
        self.assertTrue(native.status()["ready"])
        self.assertEqual(self.store.events(self.actor)["messages"], [])

    def test_identity_capability_versions_are_strict_and_additive(self):
        health = self.service.identity_health()
        variants = [{**health, "schema": value} for value in (True, 1.0, "1", 2)]
        variants += [{**health, "capabilities": None}, {**health, "capabilities": []}]
        for feature in ('player_proof', 'instance_sessions', 'connection_context', 'resource_recipients', 'policy_revision'):
            for value in (None, True, 1.0, "1", 2):
                capabilities = {**health["capabilities"], feature: value}
                variants.append({**health, "capabilities": capabilities})
            capabilities = {key: value for key, value in health["capabilities"].items() if key != feature}
            variants.append({**health, "capabilities": capabilities})
        for answer in variants:
            with self.subTest(answer=answer), patch.object(self.service, "identity_health", return_value=answer):
                with self.assertRaises(AuthorityUnavailable):
                    self.adapter.bind(self.actor.credential)
        extended = {**health, "capabilities": {**health["capabilities"], "future_extra": 7}}
        with patch.object(self.service, "identity_health", return_value=extended):
            self.assertEqual(self.adapter.bind(self.actor.credential), self.actor)

    def test_missing_signed_connection_field_cannot_be_silently_downgraded(self):
        claims = self.service.identity_inspect(self.actor.credential, "wavechat")
        claims.pop("connection")
        with patch.object(self.service, "identity_inspect", return_value=claims):
            with self.assertRaises(AuthorityUnavailable):
                self.adapter.bind(self.actor.credential)
        # An explicit empty context remains supported for real legacy proofs.
        self.assertEqual(self.adapter.bind(self.actor.credential).connection, "")

    def test_generated_pairing_bootstraps_channels_and_preserves_revocation(self):
        from w4ve import Server
        from pairing import configure
        root = self.work / "operator"
        (root / "server").mkdir()
        (root / "w4ve.toml").write_text('[server]\nkind="server"\ngame_dir="server"\n')
        server = Server(root)
        spec = {"audience": "wavechat", "enabled_setting": "native_chat", "url_setting": "public_url",
                "consumer_config": "w4ve/service/chat/native.json", "issuer_config": "config/wavechat/w4ve-identity.json",
                "resources": [{"id": "channel:general", "name": "General", "operations": ["chat.read", "chat.publish"]}]}
        settings = {"native_chat": True, "public_url": "https://chat.example.test"}
        paired = configure(server, "wavechat-server", spec, settings)
        cfg = SimpleNamespace(NATIVE_CHAT_ENABLED=True, COMMUNITY="", ROOT=root,
                              IDENTITY_TOKEN=self.service.token, IDENTITY_ADDRESS=self.service.address,
                              CHAT_DB=self.work / "paired-chat.db", PUBLIC_URL=settings["public_url"],
                              PAIRING_CONFIG=paired["consumer_config"])
        native, problem = from_config(cfg)
        self.assertIsNotNone(native, problem)
        issuer = json.loads(Path(paired["issuer_config"]).read_text())
        proof = signed(issuer["secret"], community=issuer["community"], instance=issuer["instance"])
        application = FastAPI()
        application.include_router(native.router)
        http = TestClient(application)
        session = http.post("/v2/chat/session", json={"proof": proof})
        self.assertEqual(session.status_code, 200, session.text)
        headers = {"Authorization": "Bearer " + session.json()["token"]}
        body = {"channel": "general", "body": "paired", "nonce": "paired"}
        self.assertEqual(http.post("/v2/chat/messages", headers=headers, json=body).status_code, 200)
        self.assertEqual(http.post("/v2/chat/messages", headers=headers,
                                   json={**body, "channel": "private"}).status_code, 403)
        self.control("grants", community=issuer["community"], audience="wavechat", resource="channel:general",
                     subject="*", operations=[])
        again = configure(server, "wavechat-server", spec, settings)
        # Same answers again: nothing new for Minecraft to read (RESTART-NEEDED).
        self.assertFalse(again.pop("changed"))
        self.assertEqual(again, {k: v for k, v in paired.items() if k != "changed"})
        self.assertEqual(http.post("/v2/chat/messages", headers=headers, json=body).status_code, 403)
        self.assertEqual(http.post("/v2/chat/session", json={"proof": proof}).status_code, 401)
        cfg.PUBLIC_URL = "https://another.example.test"
        self.assertIsNone(from_config(cfg)[0])

    def test_revocation_resets_feed_and_blocks_write_replay(self):
        self.grant(["chat.read", "chat.publish"])
        self.store.create(self.actor, "general", "hello", "first")
        old = self.store.events(self.actor)
        self.grant([])
        result = self.store.events(self.actor, old["cursor"], old["generation"])
        self.assertTrue(result["reset"])
        self.assertEqual(result["messages"], [])
        with self.assertRaises(Denied):
            self.store.create(self.actor, "general", "hello", "first")

    def test_forged_profile_and_another_community_are_refused(self):
        self.grant(["chat.read", "chat.publish"])
        for fake in (replace(self.actor, name="Bob"), replace(self.actor, origin="other"),
                     replace(self.actor, subject="minecraft:" + uuid.uuid4().hex), replace(self.actor, connection="a" * 32)):
            with self.assertRaises(Denied):
                self.store.create(fake, "general", "forged", "fake")
        secret = self.control("instances", community="beta", instance="smp")["secret"]
        with self.assertRaises(Denied):
            self.adapter.exchange(signed(secret, community="beta"))

    def test_blocked_session_and_service_failure_do_not_allow_access(self):
        self.grant(["chat.read", "chat.publish"])
        self.control("block", community="alpha", subject=self.actor.subject, blocked=True)
        with self.assertRaises(Denied):
            self.store.create(self.actor, "general", "no", "blocked")
        self.api.stop()
        with self.assertRaises(AuthorityUnavailable):
            self.store.create(self.actor, "general", "no", "offline")

    def test_native_http_create_reply_edit_react_and_delete_without_discord_or_music(self):
        self.grant(["chat.read", "chat.publish", "chat.edit", "chat.react", "chat.delete"])
        note = signed(self.secret, player=uuid.uuid4().hex, name="Bob")
        session = self.http.post("/v2/chat/session", json={"proof": note})
        self.assertEqual(session.status_code, 200, session.text)
        first = self.http.post("/v2/chat/messages", headers=self.headers,
                               json={"channel": "general", "body": "hello", "nonce": "create"})
        self.assertEqual(first.status_code, 200, first.text)
        mid = first.json()["id"]
        reply = self.http.post("/v2/chat/messages", headers=self.headers,
                               json={"channel": "general", "body": "answer", "nonce": "reply", "reply_to": mid})
        self.assertEqual(reply.json()["reply_to"], mid)
        changed = self.http.post("/v2/chat/messages/" + mid + "/edit", headers=self.headers,
                                 json={"body": "edited", "revision": 1, "nonce": "edit"})
        self.assertEqual(changed.json()["revision"], 2)
        reacted = self.http.post("/v2/chat/messages/" + mid + "/react", headers=self.headers,
                                 json={"emoji": "♥", "active": True, "nonce": "reaction"})
        self.assertEqual(reacted.json()["reactions"], {"♥": 1})
        deleted = self.http.post("/v2/chat/messages/" + mid + "/delete", headers=self.headers,
                                 json={"revision": 3, "nonce": "delete"})
        self.assertTrue(deleted.json()["deleted"])
        self.assertEqual(deleted.json()["body"], "")
        feed = self.http.get("/v2/chat/events", headers=self.headers).json()
        self.assertEqual(len(feed["messages"]), 2)
        self.assertNotIn(self.actor.credential, json.dumps(feed))

    def test_a_session_cannot_flood_the_hub_faster_than_a_person_types(self):
        # 20-dic: no limit at all before; 8000 characters as fast as a script.
        self.grant(["chat.read", "chat.publish", "chat.react"])
        now = [1000.0]
        application = FastAPI()
        application.include_router(create_router(self.store, self.adapter, clock=lambda: now[0]))
        http = TestClient(application)
        codes = [http.post("/v2/chat/messages", headers=self.headers,
                           json={"channel": "general", "body": "m%d" % i, "nonce": "flood%d" % i}).status_code
                 for i in range(9)]
        self.assertEqual(codes, [200] * 8 + [429])
        mid = self.store.history(self.actor, "general", 0, "", 1)["messages"][-1]["id"]
        self.assertEqual(http.post("/v2/chat/messages/" + mid + "/react", headers=self.headers,
                                   json={"emoji": "\u2665", "active": True, "nonce": "r1"}).status_code, 200)
        now[0] += 11
        self.assertEqual(http.post("/v2/chat/messages", headers=self.headers,
                                   json={"channel": "general", "body": "later", "nonce": "later"}).status_code, 200)

    def test_native_http_denies_forged_fields_private_channel_and_failed_authority(self):
        self.grant(["chat.read", "chat.publish"])
        self.assertEqual(self.http.get("/v2/chat/events").status_code, 401)
        bad = {"channel": "general", "body": "hello", "nonce": "first", "name": "Admin"}
        self.assertEqual(self.http.post("/v2/chat/messages", headers=self.headers, json=bad).status_code, 400)
        bad.pop("name")
        bad["channel"] = "private"
        self.assertEqual(self.http.post("/v2/chat/messages", headers=self.headers, json=bad).status_code, 403)
        self.assertEqual(self.http.post("/v2/chat/session", json={"proof": "not signed"}).status_code, 401)
        self.assertEqual(self.http.post("/v2/chat/session", content=b"x" * 20000).status_code, 413)
        self.api.stop()
        self.assertEqual(self.http.get("/v2/chat/events", headers=self.headers).status_code, 503)


if __name__ == "__main__":
    unittest.main()
