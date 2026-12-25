"""Reconnects of one UUID do not share temporary filters or queued live delivery."""
from dataclasses import replace
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hub.core_store import Actor, CoreStore, Denied, connected_contexts


class ContextTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "chat.db"
        self.uuid = "466a0fbd7b87431cab58c1887f577deb"
        self.first = Actor("alpha", "minecraft:" + self.uuid, "Alice", "smp", connection="a" * 32)
        self.second = replace(self.first, connection="b" * 32)
        self.author = Actor("alpha", "minecraft:" + "c" * 32, "Bob", "creative")
        self.store = self.open()
        self.store.configure_channel("general", "General")
        self.store.configure_binding("smp", "general", "smp", ["created"], delivery_mode="live", delivery_ttl=30)

    def open(self):
        return CoreStore(self.path, "alpha", lambda *args: True, lambda actor: "policy")

    def publish(self, nonce="create"):
        with patch("hub.core_store.time.time", return_value=1000):
            return self.store.create(self.author, "general", "foreign", nonce)

    def claim(self, actor=None, now=1000):
        actor = actor or self.first
        return self.store.claim_deliveries("smp", lambda channel: [self.uuid], contexts={self.uuid: actor.connection}, now=now)

    def validate(self, item, actor):
        with patch("hub.core_store.time.time", return_value=1001):
            return self.store.delivery_audience("smp", item["id"], item["lease"], lambda channel, players: players,
                                                contexts={self.uuid: actor.connection})

    def test_temporary_preferences_are_connection_owned_and_old_leave_cannot_clear_new(self):
        message = self.publish()
        self.store.set_filter(self.first, "creative", "session")
        self.assertEqual(self.store.events(self.first)["messages"], [])
        self.assertEqual(len(self.store.events(self.second)["messages"]), 1)
        self.store.set_filter(self.second, "creative", "session")
        self.store.clear_temporary_filters("smp", self.uuid, self.first.connection)
        self.assertEqual(self.store.filters(self.first), {"filters": []})
        self.store = self.open()
        with self.assertRaises(Denied): self.store.get(self.second, message["id"])
        self.store.clear_temporary_filters("smp", self.uuid, self.second.connection)
        self.assertEqual(self.store.get(self.second, message["id"])["body"], "foreign")

    def test_delayed_old_preference_request_does_not_replace_current_temporary_filter(self):
        self.store.set_filter(self.second, "creative", "session")
        self.store.set_filter(self.first, "creative", "session")
        self.store.set_filter(self.first, "creative", "on")
        self.assertEqual(self.store.filters(self.second), {"filters": [{"origin": "creative", "permanent": False}]})

    def test_permanent_filter_is_shared_but_legacy_start_does_not_clear_current_temporaries(self):
        self.store.set_filter(self.first, "discord", "forever")
        self.store.set_filter(self.second, "creative", "session")
        self.store.clear_temporary_filters("smp")
        self.store.clear_temporary_filters("smp", self.uuid)
        self.assertEqual(len(self.store.filters(self.second)["filters"]), 2)
        self.assertEqual(self.store.filters(self.first), {"filters": [{"origin": "discord", "permanent": True}]})

    def test_delivery_second_validation_rejects_reconnected_uuid(self):
        self.publish()
        item, = self.claim()
        self.assertEqual(item["contexts"], {self.uuid: self.first.connection})
        self.assertEqual(self.validate(item, self.second), {"players": []})
        self.assertEqual(self.claim(self.second, now=1010), [])
        self.assertEqual(self.store.receipt_delivery("smp", item["id"], item["lease"], item["players"], now=1011), {"acknowledged": True})

    def test_retry_does_not_assign_old_delivery_to_a_new_connection_of_same_uuid(self):
        self.publish()
        self.claim()
        self.store = self.open()
        self.assertEqual(self.claim(self.second, now=1010), [])
        self.publish("fresh")
        fresh, = self.claim(self.second, now=1011)
        self.assertEqual(fresh["contexts"], {self.uuid: self.second.connection})

    def test_scoped_delivery_requires_current_roster_not_just_the_old_uuid_list(self):
        self.publish()
        item, = self.claim()
        with patch("hub.core_store.time.time", return_value=1001), self.assertRaises(Denied):
            self.store.delivery_audience("smp", item["id"], item["lease"], lambda channel, players: players)
        self.assertEqual(self.validate(item, self.first), {"players": [self.uuid]})

    def test_context_change_resets_feed_even_when_no_filter_changed(self):
        self.publish()
        first = self.store.events(self.first)
        second = self.store.events(self.second, first["cursor"], first["generation"])
        self.assertTrue(second["reset"])
        self.assertNotEqual(first["generation"], second["generation"])

    def test_bad_or_incomplete_context_roster_is_refused(self):
        for value in (None, [], {self.uuid: ""}, {self.uuid: True}, {"0" * 32: "a" * 32}, {}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                connected_contexts(value, [self.uuid], complete=True)


if __name__ == "__main__":
    unittest.main()
