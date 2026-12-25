"""Origin preferences narrow every native view and transport after channel ACL."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hub.core_store import Actor, CoreStore, Denied


class FilterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "chat.db"
        self.alice_uuid = "466a0fbd7b87431cab58c1887f577deb"
        self.alice = Actor("alpha", "minecraft:" + self.alice_uuid, "Alice", "smp")
        self.bob = Actor("alpha", "minecraft:" + "b" * 32, "Bob", "creative")
        self.store = self.open()
        self.store.configure_channel("general", "General")
        self.store.configure_binding("smp", "general", "smp", ["created", "edited", "deleted", "reaction"])

    def open(self):
        return CoreStore(self.path, "alpha", lambda *args: True, lambda actor: "policy1")

    def test_filter_resets_view_and_hides_read_reply_react_and_events(self):
        message = self.store.create(self.bob, "general", "foreign", "create")
        old = self.store.events(self.alice)
        self.store.set_filter(self.alice, "creative", "session")
        changed = self.store.events(self.alice, old["cursor"], old["generation"])
        self.assertTrue(changed["reset"])
        self.assertEqual(changed["messages"], [])
        for action in (lambda: self.store.get(self.alice, message["id"]),
                       lambda: self.store.create(self.alice, "general", "reply", "reply", message["id"]),
                       lambda: self.store.react(self.alice, message["id"], "x", True, "react")):
            with self.assertRaises(Denied): action()
        self.store.edit(self.bob, message["id"], "edited", 1, "edit")
        self.assertEqual(self.store.events(self.alice, changed["cursor"], changed["generation"])["events"], [])
        self.store.set_filter(self.alice, "creative", "on")
        self.assertEqual(len(self.store.events(self.alice)["messages"]), 1)

    def test_preferences_are_per_player_receiving_instance_and_persisted(self):
        self.store.set_filter(self.alice, "creative", "session")
        self.store.set_filter(self.alice, "discord", "forever")
        self.store.set_filter(self.alice, "discord", "session")  # Must not downgrade an existing forever mute.
        self.store = self.open()
        self.assertEqual(len(self.store.filters(self.alice)["filters"]), 2)
        self.store.clear_temporary_filters("creative", self.alice_uuid)
        self.assertEqual(len(self.store.filters(self.alice)["filters"]), 2)
        self.store.clear_temporary_filters("smp", "a" * 32)
        self.assertEqual(len(self.store.filters(self.alice)["filters"]), 2)
        self.store.clear_temporary_filters("smp", self.alice_uuid)
        self.assertEqual(self.store.filters(self.alice), {"filters": [{"origin": "discord", "permanent": True}]})
        with self.assertRaises(ValueError): self.store.set_filter(self.alice, "smp", "forever")

    def test_muted_origin_is_excluded_from_claim_and_second_validation(self):
        self.store.create(self.bob, "general", "foreign", "create")
        self.store.set_filter(self.alice, "creative", "session")
        self.assertEqual(self.store.claim_deliveries("smp", lambda channel: [self.alice_uuid]), [])
        self.store.set_filter(self.alice, "creative", "on")
        item, = self.store.claim_deliveries("smp", lambda channel: [self.alice_uuid])
        self.store.set_filter(self.alice, "creative", "forever")
        self.assertEqual(self.store.delivery_audience("smp", item["id"], item["lease"], lambda channel, players: players), {"players": []})
        self.store.receipt_delivery("smp", item["id"], item["lease"], item["players"])

    def test_muting_latest_messages_does_not_hide_older_allowed_history(self):
        self.store.create(self.alice, "general", "own", "own")
        for i in range(101): self.store.create(self.bob, "general", str(i), "foreign" + str(i))
        self.store.set_filter(self.alice, "creative", "forever")
        self.assertEqual([m["body"] for m in self.store.events(self.alice)["messages"]], ["own"])
        self.store.authorize = lambda *args: False
        self.store.set_filter(self.alice, "creative", "on")
        self.assertEqual(self.store.events(self.alice)["messages"], [])

    def test_muted_backlog_does_not_starve_later_delivery_after_restart(self):
        for i in range(101): self.store.create(self.bob, "general", str(i), "foreign" + str(i))
        self.store.create(self.alice, "general", "deliver me", "own")
        self.store.set_filter(self.alice, "creative", "forever")
        provider = lambda channel: [self.alice_uuid]
        self.assertEqual(self.store.claim_deliveries("smp", provider), [])
        self.store = self.open()
        result, = self.store.claim_deliveries("smp", provider)
        self.assertEqual(result["payload"]["body"], "deliver me")


if __name__ == "__main__":
    unittest.main()
