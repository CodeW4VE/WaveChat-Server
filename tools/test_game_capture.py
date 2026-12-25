"""Real W4VE HTTP/SDK into the hub's canonical store; no live-player proof."""
from contextlib import closing
from dataclasses import replace
import copy
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
W4VE_ROOT = ROOT.parent / "w4ve"
sys.path[:0] = [str(ROOT), str(W4VE_ROOT), str(W4VE_ROOT / "sdk/client")]
import api
from gameevents import GameEvents
from identity import Authority
from w4ve_client import W4VE, Denied as SdkDenied
from hub.authority_client import AuthorityClient, AuthorityUnavailable
from hub.core_store import CoreStore, Denied
from hub.game_capture import GameCaptureConsumer, CaptureGap


class GameCaptureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "w4ve.toml").write_text('[services.chat]\nw4ve_events="chat"\n')
        self.authority = Authority(self.root / "w4ve/identity/authority.sqlite3")
        self.binding = self.authority.provision_binding("wavechat-server", "wavechat", [
            {"id": "channel:general", "name": "General", "operations": ["chat.read", "chat.publish"]}])
        self.journal = GameEvents(self.root / "w4ve/game/events.sqlite3", chat=True)
        self.source = self.journal.open_source(bindings=self.authority.capture_bindings())
        self.account, self.connection = uuid.uuid4().hex, uuid.uuid4().hex
        self.sequence = 0
        self.emit("server.started", {})
        self.emit("player.joined", {"uuid": self.account, "connection": self.connection, "name": "Fixture"})
        self.event = self.emit("player.chat", {"uuid": self.account, "connection": self.connection,
                                               "text": "canonical capture", "signature_sha256": ""})
        self.emit("player.left", {"uuid": self.account, "connection": self.connection})
        self.epoch = self.journal.poll(chat=True)["epoch"]
        self.api = api.Api(self.root, address="127.0.0.1:0", game_events=self.journal)
        self.assertTrue(self.api.start()[0])
        self.addCleanup(self.api.stop)
        address = "127.0.0.1:%d" % self.api.httpd.server_address[1]
        identity = W4VE(address=address, token=self.api.tokens.service_identity("chat"), timeout=2)
        self.identity_client = identity
        self.reader = W4VE(address=address, token=self.api.tokens.service_events("chat", "chat"), timeout=2)
        self.adapter = AuthorityClient(identity, self.binding["community"], (SdkDenied,),
            capture_client=self.reader, capture_owner="wavechat-server", capture_origin=self.binding["instance"])
        self.store = CoreStore(self.root / "hub/core.sqlite3", self.binding["community"],
                               self.adapter.authorize, self.adapter.revision)
        self.store.configure_channel("general", "General")
        self.store.configure_channel("private", "Private")
        self.store.configure_binding("origin", "general", self.binding["instance"], ["created"])
        self.store.configure_binding("remote", "general", "remote-instance", ["created"])
        self.consumer = self.consumer_at("cursor.sqlite3")

    def emit(self, kind, data):
        self.sequence += 1
        event = {"schema": 1, "boot": self.source.boot, "id": uuid.uuid4().hex,
                 "sequence": self.sequence, "kind": kind, "occurred": int(time.time()), "data": data}
        self.journal.append(self.source, event)
        return event

    def consumer_at(self, name):
        return GameCaptureConsumer(self.reader, self.adapter, self.store, self.root / "hub" / name, "general")

    def messages(self):
        with self.store._db() as db:
            return [dict(row) for row in db.execute("SELECT * FROM core_messages ORDER BY rowid")]

    def grants(self, operations):
        self.authority.set_grants(self.binding["community"], "wavechat", "channel:general", "*", operations)

    def test_departed_capture_is_canonical_idempotent_and_does_not_echo_to_its_origin(self):
        state = self.consumer.tick()
        first = self.messages()[0]
        self.assertEqual(first["body"], "canonical capture")
        self.assertEqual(first["subject"], "minecraft:" + self.account)
        self.assertEqual(first["created_ms"], self.event["occurred"] * 1000)
        self.assertEqual(state["cursor"], 4)
        self.assertEqual(state["imported"], 1)
        self.consumer_at("cursor.sqlite3").tick()
        self.assertEqual(len(self.messages()), 1)
        with self.store._db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM core_outbox WHERE binding='origin'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM core_outbox WHERE binding='remote'").fetchone()[0], 1)
        self.assertEqual(self.journal.roster(self.source)["players"], [])
        actor, _ = self.adapter.captured_actor(self.epoch, self.source.boot, self.event["id"], "general")
        message = self.store.get(actor, first["id"])
        self.assertEqual(message["provenance"], {"kind": "game-capture", "boot": self.source.boot,
            "event": self.event["id"], "connection": self.connection, "signature_sha256": self.event["data"]["signature_sha256"]})

    def test_crash_after_message_commit_before_cursor_commit_does_not_duplicate(self):
        create = self.store.create
        def committed_then_failed(*args, **kwargs):
            create(*args, **kwargs)
            raise AuthorityUnavailable("fixture interrupted before cursor commit")
        with patch.object(self.store, "create", committed_then_failed):
            with self.assertRaises(AuthorityUnavailable):
                self.consumer.tick()
        self.assertEqual(len(self.messages()), 1)
        self.assertEqual(self.consumer.status()["cursor"], 0)
        self.consumer.tick()
        self.assertEqual(len(self.messages()), 1)

    def test_poll_payload_is_not_a_substitute_for_the_stored_capture(self):
        poll = self.reader.game_events
        def altered(*args, **kwargs):
            page = copy.deepcopy(poll(*args, **kwargs))
            for event in page["events"]:
                if event["kind"] == "player.chat":
                    event["data"]["text"] = "forged poll text"
            return page
        with patch.object(self.reader, "game_events", altered):
            self.consumer.tick()
        self.assertEqual(self.messages()[0]["body"], "canonical capture")

    def test_current_denial_is_skipped_without_replay_on_a_later_grant(self):
        self.grants(["chat.read"])
        state = self.consumer.tick()
        self.assertEqual(state["skipped"], 1)
        self.assertEqual(self.messages(), [])
        self.grants(["chat.read", "chat.publish"])
        self.consumer.tick()
        self.assertEqual(self.messages(), [])

    def test_revocation_between_lookup_and_commit_is_rechecked(self):
        create = self.store.create
        def revoked(*args, **kwargs):
            self.grants([])
            return create(*args, **kwargs)
        with patch.object(self.store, "create", revoked):
            self.assertEqual(self.consumer.tick()["skipped"], 1)
        self.assertEqual(self.messages(), [])

    def test_reference_actor_cannot_change_content_channel_delivery_nonce_or_perform_edits(self):
        actor, _ = self.adapter.captured_actor(self.epoch, self.source.boot, self.event["id"], "general")
        for changes in ({"body": "forged"}, {"connection": uuid.uuid4().hex}, {"name": "Other"}, {"signature_sha256": "f" * 64}):
            forged = replace(actor, **changes)
            with self.subTest(changes=changes), self.assertRaises(Denied):
                self.store.create(forged, "general", forged.body, forged.nonce(), already_delivered=True)
        for channel, body, nonce, delivered in (("private", actor.body, actor.nonce(), True),
                ("general", "forged", actor.nonce(), True), ("general", actor.body, "different", True),
                ("general", actor.body, actor.nonce(), False)):
            with self.assertRaises(Denied):
                self.store.create(actor, channel, body, nonce, already_delivered=delivered)
        message = self.store.create(actor, "general", actor.body, actor.nonce(), already_delivered=True)
        with self.assertRaises(Denied):
            self.store.edit(actor, message["id"], "replacement", 1, "edit")
        with self.assertRaises(Denied):
            self.adapter.bind(actor.credential)

    def test_authority_outage_does_not_advance_the_cursor_or_convert_into_a_permanent_denial(self):
        with patch.object(self.reader, "game_event_authorize_chat", side_effect=OSError("fixture network failure")):
            with self.assertRaises(AuthorityUnavailable):
                self.consumer.tick()
        self.assertEqual(self.consumer.status()["cursor"], 0)
        self.assertEqual(self.messages(), [])
        self.consumer.tick()
        self.assertEqual(len(self.messages()), 1)

    def test_retention_gap_is_persisted_and_requires_explicit_reconciliation(self):
        with closing(sqlite3.connect(self.consumer.path)) as db, db:
            db.execute("UPDATE capture_cursor SET epoch=?,cursor=2", (self.epoch,))
        self.journal.clock = lambda: time.time() + self.journal.retention + 1
        with self.assertRaises(CaptureGap):
            self.consumer.tick()
        self.assertEqual(self.consumer.status()["needs_reconciliation"], 1)
        with self.assertRaises(CaptureGap):
            self.consumer_at("cursor.sqlite3").tick()
        self.assertEqual(self.messages(), [])

    def test_epoch_replacement_stops_old_cursor_and_same_event_nonce_remains_stable(self):
        self.consumer.tick()
        first = self.messages()[0]["id"]
        with self.journal._db() as db:
            db.execute("UPDATE game_meta SET value=? WHERE key='epoch'", (uuid.uuid4().hex,))
        with self.assertRaises(CaptureGap):
            self.consumer.tick()
        self.consumer_at("explicit-fresh-cursor.sqlite3").tick()
        self.assertEqual([message["id"] for message in self.messages()], [first])

    def stop_at_epoch_gap(self):
        self.consumer.tick()
        with self.journal._db() as db:
            db.execute("UPDATE game_meta SET value=? WHERE key='epoch'", (uuid.uuid4().hex,))
        with self.assertRaises(CaptureGap):
            self.consumer.tick()

    def maintenance_fixture(self):
        """Use real exec-service/parser/child/HTTP; installed tests use installed paths."""
        import w4ve
        self.consumer = self.consumer_at('wavechat-capture.sqlite3')
        paired = self.root / 'consumer.json'
        paired.write_text(json.dumps({'schema': 1, 'owner': 'wavechat-server',
            'audience': 'wavechat', 'community': self.binding['community'],
            'instance': self.binding['instance'], 'resources': self.binding['resources']}))
        (self.root / 'w4ve.toml').write_text('[server]\nkind="server"\n[api]\nlisten=' + json.dumps(self.reader.address) + '\n')
        server = w4ve.Server(self.root)
        hub_root = Path(sys.modules[GameCaptureConsumer.__module__].__file__).resolve().parents[1]
        server.set_service('chat', {'command': [sys.executable, '-m', 'hub.main'],
            'w4ve_api': 'identity', 'w4ve_events': 'chat', 'env': {
                'PYTHONPATH': str(hub_root), 'W4VE_PAIRING_CONFIG': str(paired),
                'W4VE_DATA_DIR': str(self.consumer.path.parent), 'W4VE_CAPTURE_CHANNEL': 'general'}})
        self.reader.token = self.api.tokens.service_events('chat', 'chat')
        self.stop_at_epoch_gap()

    def maintenance(self, action, *options, ok=True):
        runtime_root = Path(api.__file__).resolve().parent
        env = {k: v for k, v in os.environ.items() if not k.startswith('W4VE_')}
        result = subprocess.run([sys.executable, str(runtime_root / 'w4ve.py'),
            '--dir', str(self.root), 'exec-service', '--python-module', 'hub.game_capture',
            'chat', '--', action, *options], env=env, cwd=self.root,
            capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stdout + result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload['ok'], ok)
        self.assertNotIn(self.reader.token, result.stdout + result.stderr)
        self.assertNotIn(self.identity_client.token, result.stdout + result.stderr)
        return payload.get('result')

    def test_cli_review_apply_and_repeat_preserve_events_after_checkpoint(self):
        self.maintenance_fixture()
        self.assertEqual(self.maintenance('status')['gap'], 1)
        plan = self.maintenance('preview')
        self.emit('player.joined', {'uuid': self.account, 'connection': self.connection, 'name': 'Fixture'})
        self.emit('player.chat', {'uuid': self.account, 'connection': self.connection,
                                  'text': 'after CLI checkpoint', 'signature_sha256': ''})
        self.maintenance('apply', '--plan', plan['id'], ok=False)
        self.assertTrue(self.maintenance('apply', '--plan', plan['id'], '--accept-history-loss')['applied'])
        self.consumer.tick()
        self.assertTrue(self.maintenance('apply', '--plan', plan['id'], '--accept-history-loss')['duplicate'])
        self.assertEqual(self.maintenance('status')['cursor'], 6)
        self.assertEqual([m['body'] for m in self.messages()], ['canonical capture', 'after CLI checkpoint'])

    def test_cli_revoked_grant_does_not_reset_cursor_and_status_remains_available(self):
        self.maintenance_fixture()
        plan = self.maintenance('preview')
        import w4ve
        server = w4ve.Server(self.root)
        service = dict(server.config['services']['chat'])
        service.pop('w4ve_events')
        server.set_service('chat', service)
        self.maintenance('apply', '--plan', plan['id'], '--accept-history-loss', ok=False)
        self.maintenance('preview', ok=False)
        self.assertEqual(self.maintenance('status')['gap'], 1)
        self.assertEqual(len(self.messages()), 1)

    def test_cli_rejects_expired_review_and_changed_epoch(self):
        self.maintenance_fixture()
        plan = self.maintenance('preview')
        with closing(sqlite3.connect(self.consumer.path)) as db, db:
            expired = dict(plan, expires=0)
            db.execute('UPDATE capture_recovery_plans SET preview=? WHERE id=?', (json.dumps(expired), plan['id']))
        self.maintenance('apply', '--plan', plan['id'], '--accept-history-loss', ok=False)
        plan = self.maintenance('preview')
        with self.journal._db() as db:
            db.execute("UPDATE game_meta SET value=? WHERE key='epoch'", (uuid.uuid4().hex,))
        self.maintenance('apply', '--plan', plan['id'], '--accept-history-loss', ok=False)
        self.assertEqual(self.maintenance('status')['gap'], 1)

    def test_cli_audit_failure_rolls_back_then_same_plan_retries(self):
        self.maintenance_fixture()
        plan = self.maintenance('preview')
        before = self.maintenance('status')
        with closing(sqlite3.connect(self.consumer.path)) as db, db:
            db.execute("CREATE TRIGGER qa_audit_failure BEFORE INSERT ON capture_recovery_log BEGIN SELECT RAISE(ABORT,'fixture interrupted'); END")
        self.maintenance('apply', '--plan', plan['id'], '--accept-history-loss', ok=False)
        self.assertEqual(self.maintenance('status'), before)
        with closing(sqlite3.connect(self.consumer.path)) as db, db:
            db.execute('DROP TRIGGER qa_audit_failure')
        self.assertTrue(self.maintenance('apply', '--plan', plan['id'], '--accept-history-loss')['applied'])
        with closing(sqlite3.connect(self.consumer.path)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM capture_recovery_log').fetchone()[0], 1)

    def test_cli_doctor_reports_gap_and_health_without_mutating_cursor(self):
        self.maintenance_fixture()
        before = self.consumer.path.read_bytes()
        report = self.maintenance('doctor')
        self.assertFalse(report['healthy'])
        self.assertEqual(report['next_action'], 'review_preview')
        self.assertEqual(self.consumer.path.read_bytes(), before)
        with closing(sqlite3.connect(self.consumer.path)) as db:
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='capture_recovery_plans'").fetchone())
        plan = self.maintenance('preview')
        self.maintenance('apply', '--plan', plan['id'], '--accept-history-loss')
        self.assertTrue(self.maintenance('doctor')['healthy'])
        before = self.consumer.path.read_bytes()
        with self.journal._db() as db:
            db.execute("UPDATE game_meta SET value=? WHERE key='epoch'", (uuid.uuid4().hex,))
        report = self.maintenance('doctor')
        self.assertFalse(report['healthy'])
        self.assertEqual(report['next_action'], 'let_consumer_record_gap')
        self.assertEqual(self.consumer.path.read_bytes(), before)

    def test_cli_doctor_requires_current_reader_grant(self):
        self.maintenance_fixture()
        import w4ve
        server = w4ve.Server(self.root)
        service = dict(server.config['services']['chat'])
        service.pop('w4ve_events')
        server.set_service('chat', service)
        self.maintenance('doctor', ok=False)
        self.assertEqual(self.maintenance('status')['gap'], 1)

    def test_reviewed_recovery_skips_only_checkpoint_and_repeated_apply_does_not_skip_new_events(self):
        self.stop_at_epoch_gap()
        before = self.messages()
        recovery = self.consumer.recovery()
        plan = recovery.preview()
        self.assertEqual(plan['checkpoint']['tail'], 4)
        self.assertEqual(self.consumer.status()['needs_reconciliation'], 1)
        self.assertNotIn('canonical capture', json.dumps(plan))
        self.emit('player.joined', {'uuid': self.account, 'connection': self.connection, 'name': 'Fixture'})
        self.emit('player.chat', {'uuid': self.account, 'connection': self.connection, 'text': 'after reviewed checkpoint', 'signature_sha256': ''})
        with self.assertRaises(ValueError):
            recovery.apply(plan['id'])
        self.assertTrue(recovery.apply(plan['id'], accept_history_loss=True)['applied'])
        self.assertEqual(self.messages(), before)
        self.assertEqual(self.consumer.status()['cursor'], 4)
        self.consumer.tick()
        self.assertEqual([m['body'] for m in self.messages()], ['canonical capture', 'after reviewed checkpoint'])
        self.assertTrue(recovery.apply(plan['id'], accept_history_loss=True)['duplicate'])
        self.assertEqual(self.consumer.status()['cursor'], 6)
        with closing(sqlite3.connect(self.consumer.path)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM capture_recovery_log').fetchone()[0], 1)

    def test_recovery_refuses_healthy_cursor_missing_tail_and_expired_review(self):
        recovery = self.consumer.recovery(clock=lambda: 1000)
        with self.assertRaises(ValueError):
            recovery.preview()
        self.stop_at_epoch_gap()
        page = self.reader.game_events(0, epoch='', limit=1, chat=True)
        page.pop('tail')
        with patch.object(self.reader, 'game_events', return_value=page), self.assertRaises(AuthorityUnavailable):
            recovery.preview()
        plan = recovery.preview()
        with patch.object(recovery, 'clock', return_value=1300), self.assertRaises(ValueError):
            recovery.apply(plan['id'], accept_history_loss=True)
        self.assertEqual(self.consumer.status()['needs_reconciliation'], 1)

    def test_recovery_rejects_a_new_epoch_or_retention_past_reviewed_checkpoint(self):
        self.stop_at_epoch_gap()
        recovery = self.consumer.recovery()
        plan = recovery.preview()
        with self.journal._db() as db:
            db.execute("UPDATE game_meta SET value=? WHERE key='epoch'", (uuid.uuid4().hex,))
        with self.assertRaises(ValueError):
            recovery.apply(plan['id'], accept_history_loss=True)
        plan = recovery.preview()
        self.emit('player.joined', {'uuid': self.account, 'connection': self.connection, 'name': 'Fixture'})
        self.journal.clock = lambda: time.time() + self.journal.retention + 1
        with self.assertRaises(ValueError):
            recovery.apply(plan['id'], accept_history_loss=True)
        self.assertEqual(self.consumer.status()['needs_reconciliation'], 1)

    def test_recovery_unavailable_reader_or_changed_local_cursor_does_not_apply(self):
        self.stop_at_epoch_gap()
        recovery = self.consumer.recovery()
        plan = recovery.preview()
        with patch.object(self.reader, 'game_events', side_effect=OSError('private fixture error')), self.assertRaises(AuthorityUnavailable):
            recovery.apply(plan['id'], accept_history_loss=True)
        with closing(sqlite3.connect(self.consumer.path)) as db, db:
            db.execute('UPDATE capture_cursor SET cursor=3')
        with self.assertRaises(ValueError):
            recovery.apply(plan['id'], accept_history_loss=True)
        self.assertEqual(self.consumer.status()['cursor'], 3)
        self.assertEqual(self.consumer.status()['needs_reconciliation'], 1)

    def test_recovery_cursor_and_audit_are_atomic(self):
        self.stop_at_epoch_gap()
        recovery = self.consumer.recovery()
        plan = recovery.preview()
        before = self.consumer.status()
        with closing(sqlite3.connect(self.consumer.path)) as db, db:
            db.execute("CREATE TRIGGER fail_qa_audit BEFORE INSERT ON capture_recovery_log BEGIN SELECT RAISE(ABORT,'fixture audit write refused'); END")
        with self.assertRaises(sqlite3.DatabaseError):
            recovery.apply(plan['id'], accept_history_loss=True)
        self.assertEqual(self.consumer.status(), before)

    def test_recovery_with_revoked_event_reader_preserves_gap_and_messages(self):
        self.stop_at_epoch_gap()
        recovery = self.consumer.recovery()
        plan = recovery.preview()
        (self.root / 'w4ve.toml').write_text('[services.chat]\n')
        before = self.messages()
        with self.assertRaises(AuthorityUnavailable):
            recovery.apply(plan['id'], accept_history_loss=True)
        self.assertEqual(self.messages(), before)
        self.assertEqual(self.consumer.status()['needs_reconciliation'], 1)

    def test_replaying_a_capture_does_not_resurrect_a_subsequently_deleted_body(self):
        self.consumer.tick()
        first = self.messages()[0]["id"]
        actor, _ = self.adapter.captured_actor(self.epoch, self.source.boot, self.event["id"], "general")
        provenance = self.store.get(actor, first)["provenance"]
        # Model a committed moderation change. The canonical event nonce must
        # return current state rather than its original cached response body.
        with self.store._db() as db:
            db.execute("UPDATE core_messages SET body='',deleted=1,revision=2 WHERE id=?", (first,))
        self.consumer_at("replay-after-delete.sqlite3").tick()
        self.assertEqual(len(self.messages()), 1)
        self.assertEqual(self.messages()[0]["body"], "")
        self.assertEqual(self.messages()[0]["deleted"], 1)
        self.assertEqual(self.store.get(actor, first)["provenance"], provenance)

    def test_malformed_pages_cannot_skip_or_import_events(self):
        page = self.reader.game_events(chat=True, limit=20)
        malformed = [dict(page, cursor=True), dict(page, events=[]), dict(page, epoch="wrong")]
        repeated = copy.deepcopy(page)
        repeated["events"].insert(1, repeated["events"][0])
        malformed.append(repeated)
        for response in malformed:
            with self.subTest(case="invalid protocol page"), patch.object(self.reader, "game_events", return_value=response):
                with self.assertRaises(AuthorityUnavailable):
                    self.consumer.tick()
            self.assertEqual(self.consumer.status()["cursor"], 0)
            self.assertEqual(self.messages(), [])

    def test_native_bootstrap_routes_only_the_explicit_paired_channel_and_supervises_consumer(self):
        from hub.native import from_config
        pairing = self.root / "pairing.json"
        public_url = "https://chat.example.test"
        pairing.write_text(json.dumps({"schema": 1, "owner": "wavechat-server",
            "community": self.binding["community"], "instance": self.binding["instance"],
            "audience": "wavechat", "public_url": public_url, "resources": self.binding["resources"]}))
        config = SimpleNamespace(NATIVE_CHAT_ENABLED=True, COMMUNITY="", PAIRING_CONFIG=str(pairing),
            PUBLIC_URL=public_url, ROOT=self.root, CHAT_DB=self.store.path,
            IDENTITY_TOKEN=self.identity_client.token, IDENTITY_ADDRESS=self.identity_client.address,
            EVENTS_TOKEN=self.reader.token, EVENTS_ADDRESS=self.reader.address,
            CAPTURE_CHANNEL="general", CAPTURE_DB=self.root / "hub/native-cursor.sqlite3")
        native, problem = from_config(config)
        self.assertEqual(problem, "")
        self.assertFalse(native.status()["ready"])
        native.start_capture()
        try:
            deadline = time.monotonic() + 20
            while native.capture_problem and time.monotonic() < deadline:
                time.sleep(.05)
            self.assertTrue(native.status()["ready"], native.status())
            self.assertEqual(len(self.messages()), 1)
            self.api.tokens.service_events("chat", None)
            deadline = time.monotonic() + 10
            while not native.capture_problem and time.monotonic() < deadline:
                time.sleep(.05)
            self.assertFalse(native.status()["ready"])
        finally:
            native.stop_capture()
        self.assertFalse(native.capture_thread.is_alive())
        config.CAPTURE_CHANNEL = "private"
        self.assertIsNone(from_config(config)[0])
        config.CAPTURE_CHANNEL = "general"
        config.EVENTS_TOKEN = ""
        self.assertIsNone(from_config(config)[0])


if __name__ == "__main__":
    unittest.main()
