"""Live Minecraft delivery does not replay muted/offline/expired chat into the game."""
from pathlib import Path
from contextlib import closing
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hub.core_store import Actor, Conflict, CoreStore


class LiveDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "chat.db"
        self.alice = "466a0fbd7b87431cab58c1887f577deb"
        self.bob = "b" * 32
        self.actor = Actor("alpha", "minecraft:" + self.alice, "Alice", "creative")
        self.reader = Actor("alpha", "minecraft:" + self.bob, "Bob", "smp")
        self.store = self.open()
        self.store.configure_channel("general", "General")
        self.live()

    def open(self):
        return CoreStore(self.path, "alpha", lambda *args: True, lambda actor: "policy")

    def live(self, **changes):
        config = dict(delivery_mode="live", delivery_ttl=30)
        config.update(changes)
        self.store.configure_binding("smp", "general", "smp", ["created", "edited", "deleted", "reaction"], **config)

    def publish(self, nonce="create", at=1000):
        with patch("hub.core_store.time.time", return_value=at):
            return self.store.create(self.actor, "general", "foreign", nonce)

    def claim(self, players=None, at=1000):
        return self.store.claim_deliveries("smp", lambda channel: [self.bob] if players is None else players, now=at)

    def test_unmute_does_not_replay_live_delivery_but_history_is_available(self):
        message = self.publish()
        self.store.set_filter(self.reader, "creative", "forever")
        self.assertEqual(self.claim(), [])
        self.store = self.open()
        self.store.set_filter(self.reader, "creative", "on")
        self.assertEqual(self.claim(at=1001), [])
        self.assertEqual(self.store.get(self.reader, message["id"])["body"], "foreign")

    def test_empty_offline_audience_is_settled_not_sent_to_next_joiner(self):
        self.publish()
        self.assertEqual(self.claim([]), [])
        self.assertEqual(self.claim(at=1001), [])

    def test_expired_pending_delivery_does_not_reappear_after_access_is_granted(self):
        message = self.publish()
        self.assertEqual(self.claim(at=1030), [])
        self.assertEqual(self.claim(at=1040), [])
        self.assertEqual(self.store.get(self.reader, message["id"])["body"], "foreign")

    def test_retry_is_bounded_and_does_not_expand_its_original_roster(self):
        self.publish()
        first, = self.claim()
        self.assertEqual(first["expires"], 1010)
        self.assertEqual(self.claim(at=1005), [])
        retry, = self.claim([self.alice, self.bob], at=1010)
        self.assertEqual(retry["players"], [self.bob])
        self.assertNotEqual(first["lease"], retry["lease"])
        last, = self.claim(at=1020)
        self.assertEqual(last["expires"], 1030)
        self.assertEqual(self.claim(at=1030), [])

    def test_retry_with_original_recipient_gone_is_not_given_to_someone_else(self):
        self.publish()
        self.claim()
        self.assertEqual(self.claim([self.alice], at=1010), [])
        self.assertEqual(self.claim(at=1011), [])

    def test_second_validation_permanently_narrows_live_audience(self):
        self.publish()
        item, = self.claim([self.alice, self.bob])
        self.store.set_filter(self.reader, "creative", "session")
        def validate():
            with patch("hub.core_store.time.time", return_value=1001):
                return self.store.delivery_audience("smp", item["id"], item["lease"], lambda channel, players: players)["players"]
        self.assertEqual(validate(), [self.alice])
        self.store.set_filter(self.reader, "creative", "on")
        self.assertEqual(validate(), [self.alice])
        self.assertEqual(self.claim([self.alice, self.bob], at=1010)[0]["players"], [self.alice])

    def test_all_recipients_muted_after_claim_are_settled_and_receipt_can_repeat(self):
        self.publish()
        item, = self.claim()
        self.store.set_filter(self.reader, "creative", "session")
        with patch("hub.core_store.time.time", return_value=1001):
            self.assertEqual(self.store.delivery_audience("smp", item["id"], item["lease"], lambda channel, players: players), {"players": []})
        self.store.set_filter(self.reader, "creative", "on")
        self.assertEqual(self.claim(at=1010), [])
        for _ in range(2):
            self.assertEqual(self.store.receipt_delivery("smp", item["id"], item["lease"], item["players"], now=1011), {"acknowledged": True})

    def test_reliable_binding_still_retains_empty_audience_and_has_no_live_ttl(self):
        self.store.configure_binding("archive", "general", "archive", ["created"])
        self.publish()
        self.assertEqual(self.store.claim_deliveries("archive", lambda channel: [], now=1000), [])
        item, = self.store.claim_deliveries("archive", lambda channel: [self.bob], now=9000)
        self.assertEqual(item["expires"], 9030)

    def test_policy_migration_is_explicit_and_cannot_change_audience(self):
        with self.assertRaises(Conflict): self.live(delivery_ttl=60)
        self.live(delivery_ttl=60, migrate_delivery=True)
        with self.assertRaises(Conflict):
            self.store.configure_binding("smp", "general", "foreign", ["created"], delivery_mode="live", delivery_ttl=60, migrate_delivery=True)

    def test_old_schema_upgrade_preserves_messages_and_reliable_defaults(self):
        self.publish()
        with closing(sqlite3.connect(self.path)) as db, db:
            # Recreate the pre-delivery schema without requiring DROP COLUMN
            # (SQLite 3.35+); the oldest supported hosts have SQLite 3.26.
            bindings = db.execute('SELECT id,channel,target,kinds FROM core_bindings').fetchall()
            outbox = db.execute('SELECT id,event,binding,delivered FROM core_outbox').fetchall()
            db.execute('DROP TABLE core_bindings')
            db.execute('CREATE TABLE core_bindings (id TEXT PRIMARY KEY, channel TEXT NOT NULL REFERENCES core_channels(id), target TEXT NOT NULL, kinds TEXT NOT NULL)')
            db.executemany('INSERT INTO core_bindings VALUES (?,?,?,?)', bindings)
            db.execute('DROP TABLE core_outbox')
            db.execute('CREATE TABLE core_outbox (id INTEGER PRIMARY KEY AUTOINCREMENT, event INTEGER NOT NULL REFERENCES core_events(cursor), binding TEXT NOT NULL REFERENCES core_bindings(id) ON DELETE CASCADE, delivered INTEGER NOT NULL DEFAULT 0, UNIQUE(event,binding))')
            db.executemany('INSERT INTO core_outbox VALUES (?,?,?,?)', outbox)
        self.store = self.open()
        self.assertEqual(len(self.claim(at=9000)), 1)
        self.live(migrate_delivery=True)
        self.assertEqual(self.claim(at=9030), [])
        self.assertEqual(len(self.store.events(self.reader)["messages"]), 1)


if __name__ == "__main__":
    unittest.main()
