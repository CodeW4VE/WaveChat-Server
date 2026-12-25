"""Durable target leases: no cross-instance access or historical-body replay."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hub.core_store import Actor, CoreStore, Denied


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "chat.db"
        self.alice = "466a0fbd7b87431cab58c1887f577deb"
        self.actor = Actor("alpha", "minecraft:" + self.alice, "Alice", "smp")
        self.store = self.open()
        self.store.configure_channel("general", "General")
        for target in ("smp", "creative"):
            self.store.configure_binding(target, "general", target, ["created", "edited", "deleted", "reaction"])

    def open(self):
        return CoreStore(self.path, "alpha", lambda *args: True, lambda actor: "policy1")

    def create(self):
        return self.store.create(self.actor, "general", "original", "create")

    def claim(self, target="smp", now=1000):
        return self.store.claim_deliveries(target, lambda channel: [self.alice], now=now)

    def receipt(self, item, target="smp", **changes):
        values = dict(target=target, delivery=item["id"], lease=item["lease"], players=item["players"], now=1001)
        values.update(changes)
        return self.store.receipt_delivery(**values)

    def test_target_lease_survives_restart_and_receipt_is_idempotent(self):
        self.create()
        item, = self.claim()
        self.assertEqual(self.claim(), [])
        self.store = self.open()
        self.assertEqual(self.claim(), [])
        self.assertEqual(self.receipt(item), {"acknowledged": True})
        self.assertEqual(self.receipt(item), {"acknowledged": True})
        self.assertEqual(self.claim(now=2000), [])
        other, = self.claim("creative")
        self.assertNotEqual(other["id"], item["id"])

    def test_wrong_target_secret_or_roster_cannot_ack(self):
        self.create()
        item, = self.claim()
        for changes in ({"target": "creative"}, {"lease": "forged"}, {"players": ["0" * 32]}):
            with self.subTest(changes=changes), self.assertRaises(Denied):
                self.receipt(item, **changes)
        self.receipt(item)
        with self.assertRaises(Denied):
            self.receipt(item, target="creative")

    def test_expiration_rotates_lease_and_rejects_stale_receipt(self):
        self.create()
        old, = self.claim()
        with self.assertRaises(Denied):
            self.receipt(old, now=1030)
        new, = self.claim(now=1030)
        self.assertEqual(old["id"], new["id"])
        self.assertNotEqual(old["lease"], new["lease"])
        with self.assertRaises(Denied):
            self.receipt(old, now=1031)
        self.receipt(new, now=1031)

    def test_live_acl_empty_audience_does_not_leak_or_consume(self):
        self.create()
        self.assertEqual(self.store.claim_deliveries("smp", lambda channel: [], now=1000), [])
        self.assertEqual(len(self.claim()), 1)
        self.assertEqual(self.store.claim_deliveries("foreign", lambda channel: [self.alice]), [])

    def test_late_delivery_projects_current_body_and_deletion_cancels_old_lease(self):
        message = self.create()
        self.store.edit(self.actor, message["id"], "updated", 1, "edit")
        claimed = self.claim()
        self.assertEqual(len(claimed), 2)
        self.assertTrue(all(item["payload"]["body"] == "updated" for item in claimed))
        self.store.delete(self.actor, message["id"], 2, "delete")
        with self.assertRaises(Denied):
            self.receipt(claimed[0])
        tombstone, = self.claim()
        self.assertTrue(tombstone["payload"]["deleted"])
        self.assertEqual(tombstone["payload"]["body"], "")


if __name__ == "__main__":
    unittest.main()
