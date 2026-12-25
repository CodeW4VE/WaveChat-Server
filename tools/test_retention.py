"""Chat retention: old messages go with everything hanging off them (20-dic)."""
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hub.core_store import Actor, CoreStore  # noqa: E402
from hub import retention  # noqa: E402
from tools.test_core_store import Policy  # noqa: E402

DAY = retention.DAY_MS


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "core.sqlite3"
        self.policy = Policy()
        self.store = CoreStore(self.path, "community-a", self.policy, lambda actor: self.policy.revision)
        self.alice = Actor("community-a", "mc:alice-uuid", "Alice", "instance-a")
        self.bob = Actor("community-a", "mc:bob-uuid", "Bob", "instance-b")
        self.store.configure_channel("public", "General")
        ops = ("chat.read", "chat.publish", "chat.edit", "chat.delete", "chat.react")
        self.policy.allow(self.alice.subject, "public", *ops)
        self.policy.allow(self.bob.subject, "public", *ops)

    def tearDown(self):
        self.tmp.cleanup()

    def age(self, message_id, days):
        db = sqlite3.connect(str(self.path))
        with db:
            db.execute("UPDATE core_messages SET created_ms=? WHERE id=?",
                       (int(time.time() * 1000) - days * DAY, message_id))
        db.close()

    def count(self, sql, *args):
        db = sqlite3.connect(str(self.path))
        try:
            return db.execute(sql, args).fetchone()[0]
        finally:
            db.close()

    def test_old_chat_goes_with_its_reactions_events_and_retry_keys(self):
        old = self.store.create(self.alice, "public", "secreto viejo", "n-old")
        self.store.react(self.bob, old["id"], "♥", True, "n-react")
        new = self.store.create(self.bob, "public", "te respondo", "n-new", reply_to=old["id"])
        self.age(old["id"], 100)
        self.assertEqual(retention.prune(self.path, 90), 1)
        self.assertEqual(self.count("SELECT COUNT(*) FROM core_messages WHERE id=?", old["id"]), 0)
        self.assertEqual(self.count("SELECT COUNT(*) FROM core_reactions"), 0)
        self.assertEqual(self.count("SELECT COUNT(*) FROM core_events WHERE message=?", old["id"]), 0)
        # The retry key saved the old text; it must not outlive the message.
        self.assertEqual(self.count("SELECT COUNT(*) FROM core_nonces WHERE response LIKE ?",
                                    "%secreto viejo%"), 0)
        # The reply stays, without a quote of something that is gone.
        self.assertEqual(self.count("SELECT COUNT(*) FROM core_messages WHERE id=? AND reply_to IS NULL",
                                    new["id"]), 1)

    def test_the_store_still_works_after_pruning(self):
        old = self.store.create(self.alice, "public", "viejo", "n1")
        self.age(old["id"], 100)
        before = self.store.events(self.bob)
        retention.prune(self.path, 90)
        after = self.store.events(self.bob, before["cursor"], before["generation"])
        self.assertEqual(after["events"], [])
        fresh = self.store.create(self.alice, "public", "nuevo", "n2")
        later = self.store.events(self.bob, before["cursor"], before["generation"])
        self.assertEqual([e["payload"]["id"] for e in later["events"]], [fresh["id"]])
        self.assertGreater(later["cursor"], before["cursor"], "cursors never go backwards")
        history = self.store.history(self.bob, "public")
        self.assertEqual([m["body"] for m in history["messages"]], ["nuevo"])

    def test_recent_chat_and_zero_days_are_left_alone(self):
        old = self.store.create(self.alice, "public", "viejo", "n1")
        self.store.create(self.alice, "public", "reciente", "n2")
        self.age(old["id"], 100)
        self.assertEqual(retention.prune(self.path, 0), 0)
        self.assertEqual(self.count("SELECT COUNT(*) FROM core_messages"), 2)
        self.assertEqual(retention.prune(self.path, 90), 1)
        self.assertEqual(self.count("SELECT COUNT(*) FROM core_messages"), 1)
        self.assertEqual(retention.prune(self.path, 90), 0)


    def test_queued_and_delivered_copies_for_discord_go_too(self):
        self.store.configure_binding("discord", "public", "discord", ["created", "edited", "deleted"])
        old = self.store.create(self.alice, "public", "viejo", "n1")
        self.store.edit(self.alice, old["id"], "viejo editado", 1, "n1e")
        first = self.store.pending()[0]
        self.store.acknowledge(first["id"])          # one delivered, one still queued
        self.age(old["id"], 100)
        self.assertEqual(self.count("SELECT COUNT(*) FROM core_outbox"), 2)
        self.assertEqual(retention.prune(self.path, 90), 1)
        self.assertEqual(self.count("SELECT COUNT(*) FROM core_outbox"), 0)
        self.assertEqual(self.count("SELECT COUNT(*) FROM core_events"), 0)
        db = sqlite3.connect(str(self.path))
        self.assertEqual(list(db.execute("PRAGMA foreign_key_check")), [])
        db.close()
        fresh = self.store.create(self.alice, "public", "nuevo", "n2")
        self.assertEqual([d["message"] for d in self.store.pending()], [fresh["id"]])


if __name__ == "__main__":
    unittest.main()
