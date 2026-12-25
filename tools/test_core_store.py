"""Native core behavior with isolated stores and explicit live policy fixtures."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hub.core_store import Actor, Conflict, CoreStore, Denied


class Policy:
    def __init__(self):
        self.revision = 1
        self.grants = {}

    def allow(self, subject, channel, *operations):
        self.grants[subject, channel] = set(operations)
        self.revision += 1

    def __call__(self, actor, channel, operation):
        return operation in self.grants.get((actor.subject, channel), set())


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "chat.sqlite3"
        self.policy = Policy()
        self.store = self.open()
        self.alice = Actor("community-a", "mc:alice-uuid", "Alice", "instance-a")
        self.bob = Actor("community-a", "mc:bob-uuid", "Bob", "instance-b")
        self.store.configure_channel("public", "General")
        self.store.configure_channel("private", "Private")
        self.operations = ("chat.read", "chat.publish", "chat.edit", "chat.delete", "chat.react")
        self.policy.allow(self.alice.subject, "public", *self.operations)
        self.policy.allow(self.alice.subject, "private", *self.operations)
        self.policy.allow(self.bob.subject, "public", *self.operations)

    def open(self):
        return CoreStore(self.path, "community-a", self.policy, lambda actor: self.policy.revision)

    def test_native_ids_and_restart(self):
        message = self.store.create(self.alice, "public", "hello", "first")
        self.assertTrue(message["id"].startswith("m_"))
        self.assertFalse(message["id"].isdecimal())
        self.assertEqual(self.open().get(self.bob, message["id"]), message)
        feed = self.store.events(self.bob)
        self.assertEqual(feed["messages"], [message])
        self.assertEqual(self.open().events(self.bob)["generation"], feed["generation"])

    def test_native_provenance_is_stable_through_edits_and_deletion(self):
        message = self.store.create(self.alice, "public", "original", "provenance")
        self.assertEqual(message["provenance"], {"kind": "native"})
        edited = self.store.edit(self.alice, message["id"], "edited", 1, "provenance-edit")
        self.assertEqual(edited["provenance"], message["provenance"])
        deleted = self.store.delete(self.alice, message["id"], 2, "provenance-delete")
        self.assertEqual(deleted["provenance"], message["provenance"])

    def test_existing_database_is_migrated_without_inventing_provenance(self):
        message = self.store.create(self.alice, "public", "legacy", "before-migration")
        with self.store._db() as db:
            db.execute("DROP TABLE core_provenance")
        migrated = self.open()
        self.assertEqual(migrated.get(self.alice, message["id"])["provenance"], {"kind": "unattributed"})
        replay = migrated.create(self.alice, "public", "legacy", "before-migration")
        self.assertEqual(replay["provenance"], {"kind": "unattributed"})
        self.assertEqual(migrated.create(self.alice, "public", "new", "after-migration")["provenance"], {"kind": "native"})

    def test_nonce_survives_restart_and_rejects_changed_payload(self):
        first = self.store.create(self.alice, "public", "hello", "first")
        self.assertEqual(self.open().create(self.alice, "public", "hello", "first"), first)
        with self.assertRaises(Conflict):
            self.store.create(self.alice, "public", "different", "first")
        self.assertEqual(len(self.store.events(self.alice)["messages"]), 1)

    def test_concurrent_retries_create_one_message_event_and_delivery(self):
        self.store.configure_binding("discord-main", "public", "discord-main", ["created"])
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.store.create(self.alice, "public", "once", "same"), range(8)))
        self.assertEqual(len({result["id"] for result in results}), 1)
        self.assertEqual(self.store.events(self.alice)["cursor"], 1)
        self.assertEqual(len(self.store.pending()), 1)

    def test_private_message_not_readable_or_in_feed(self):
        message = self.store.create(self.alice, "private", "secret", "private")
        with self.assertRaises(Denied):
            self.store.get(self.bob, message["id"])
        self.assertEqual(self.store.events(self.bob)["messages"], [])
        before = self.store.events(self.bob)
        self.store.edit(self.alice, message["id"], "still secret", 1, "edit")
        feed = self.store.events(self.bob, before["cursor"], before["generation"])
        self.assertEqual(feed["events"], [])

    def test_cross_channel_reply_cannot_copy_private_content(self):
        private = self.store.create(self.alice, "private", "secret", "private")
        with self.assertRaises(Denied):
            self.store.create(self.alice, "public", "reply", "reply", private["id"])
        self.assertEqual(self.store.events(self.alice)["cursor"], 1)

    def test_reply_keeps_native_reference(self):
        first = self.store.create(self.alice, "public", "same text", "one")
        second = self.store.create(self.alice, "public", "same text", "two")
        reply = self.store.create(self.bob, "public", "answer", "reply", first["id"])
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(reply["reply_to"], first["id"])

    def test_permissions_rechecked_on_nonce_replay(self):
        self.store.create(self.alice, "public", "hello", "first")
        self.policy.allow(self.alice.subject, "public")
        with self.assertRaises(Denied):
            self.store.create(self.alice, "public", "hello", "first")

    def test_revocation_resets_client_view(self):
        self.store.create(self.alice, "public", "hello", "first")
        previous = self.store.events(self.bob)
        self.policy.allow(self.bob.subject, "public")
        result = self.store.events(self.bob, previous["cursor"], previous["generation"])
        self.assertTrue(result["reset"])
        self.assertEqual(result["messages"], [])

    def test_edit_ownership_and_revision(self):
        first = self.store.create(self.alice, "public", "hello", "first")
        with self.assertRaises(Denied):
            self.store.edit(self.bob, first["id"], "forged", 1, "forged")
        changed = self.store.edit(self.alice, first["id"], "changed", 1, "edit")
        self.assertEqual(changed["revision"], 2)
        with self.assertRaises(Conflict):
            self.store.edit(self.alice, first["id"], "stale", 1, "stale")
        self.assertEqual(self.store.get(self.bob, first["id"])["body"], "changed")

    def test_reactions_are_per_actor_and_explicit_intent(self):
        message = self.store.create(self.alice, "public", "hello", "first")
        self.store.react(self.alice, message["id"], "♥", True, "a")
        self.store.react(self.bob, message["id"], "♥", True, "b")
        self.store.react(self.bob, message["id"], "♥", True, "b2")
        self.assertEqual(self.store.get(self.alice, message["id"])["reactions"], {"♥": 2})
        changed = self.store.react(self.bob, message["id"], "♥", False, "remove")
        self.assertEqual(changed["reactions"], {"♥": 1})
        self.assertEqual(changed["own_reactions"], [])
        self.assertEqual(self.store.get(self.alice, message["id"])["own_reactions"], ["♥"])

    def test_delete_redacts_late_read_replay_and_pending_delivery(self):
        self.store.configure_binding("discord", "public", "discord", ["created", "edited", "deleted"])
        previous = self.store.events(self.bob)
        message = self.store.create(self.alice, "public", "erase me", "first")
        self.store.delete(self.alice, message["id"], 1, "delete")
        self.assertEqual(self.store.create(self.alice, "public", "erase me", "first")["body"], "")
        self.assertTrue(self.store.get(self.bob, message["id"])["deleted"])
        events = self.store.events(self.bob, previous["cursor"], previous["generation"])["events"]
        self.assertTrue(all(event["payload"]["body"] == "" for event in events))
        self.assertEqual([row["kind"] for row in self.store.pending()], ["deleted"])
        with self.assertRaises(Conflict):
            self.store.react(self.bob, message["id"], "♥", True, "late")

    def test_outbox_is_durable_and_does_not_echo_to_origin(self):
        self.store.configure_binding("back", "public", "instance-a", ["created"])
        self.store.configure_binding("other", "public", "instance-b", ["created"])
        self.store.create(self.alice, "public", "hello", "first", already_delivered=True)
        pending = self.open().pending()
        self.assertEqual([row["target"] for row in pending], ["instance-b"])
        self.store.acknowledge(pending[0]["id"])
        self.assertEqual(self.open().pending(), [])

    def test_binding_cannot_silently_change_audience(self):
        self.store.configure_binding("route", "private", "private-discord", ["created"])
        with self.assertRaises(Conflict):
            self.store.configure_binding("route", "private", "public-discord", ["created"])

    def test_edits_reactions_and_deletes_return_to_message_origin(self):
        self.store.configure_binding("home", "public", "instance-a", ["created", "edited", "reaction", "deleted"])
        first = self.store.create(self.alice, "public", "hello", "first", already_delivered=True)
        self.assertEqual(self.store.pending(), [])
        self.store.edit(self.alice, first["id"], "edited", 1, "edit")
        self.store.react(self.bob, first["id"], "♥", True, "reaction")
        self.assertEqual([row["kind"] for row in self.store.pending()], ["edited", "reaction"])

    def test_http_creation_requires_delivery_to_origin_when_game_has_not_received_it(self):
        self.store.configure_binding("home", "public", "instance-a", ["created"])
        self.store.create(self.alice, "public", "from API", "api")
        self.assertEqual([row["target"] for row in self.store.pending()], ["instance-a"])

    def test_snapshot_order_is_insertion_order_even_when_clock_is_equal(self):
        from unittest.mock import patch
        with patch("hub.core_store.time.time", return_value=1000):
            rows = [self.store.create(self.alice, "public", str(i), "msg" + str(i)) for i in range(10)]
        self.assertEqual([message["id"] for message in self.store.events(self.alice)["messages"]],
                         [message["id"] for message in rows])

    def test_failed_event_write_rolls_back_message_nonce_and_delivery(self):
        from unittest.mock import patch
        self.store.configure_binding("other", "public", "instance-b", ["created"])
        with patch.object(self.store, "_emit", side_effect=OSError("disk failure")):
            with self.assertRaises(OSError):
                self.store.create(self.alice, "public", "not committed", "retry")
        self.assertEqual(self.store.events(self.alice)["messages"], [])
        self.assertEqual(self.store.pending(), [])
        self.store.create(self.alice, "public", "not committed", "retry")
        self.assertEqual(self.store.events(self.alice)["cursor"], 1)

    def test_moderation_replay_requires_current_moderation_permission(self):
        message = self.store.create(self.alice, "public", "original", "first")
        self.policy.allow(self.bob.subject, "public", *self.operations, "chat.moderate")
        self.store.edit(self.bob, message["id"], "moderated", 1, "mod")
        self.policy.allow(self.bob.subject, "public", *self.operations)
        with self.assertRaises(Denied):
            self.store.edit(self.bob, message["id"], "moderated", 1, "mod")

    def test_wrong_community_cannot_open_read_or_mutate(self):
        first = self.store.create(self.alice, "public", "hello", "first")
        stranger = Actor("community-b", self.alice.subject, "Alice", self.alice.origin)
        with self.assertRaises(Conflict):
            CoreStore(self.path, "community-b", self.policy, lambda actor: self.policy.revision)
        with self.assertRaises(Denied):
            self.store.get(stranger, first["id"])
        with self.assertRaises(Denied):
            self.store.create(stranger, "public", "forged", "forged")
        with self.assertRaises(Denied):
            self.store.events(stranger)

    def test_history_pages_cross_the_live_window_without_duplicates(self):
        created = [self.store.create(self.alice, 'public', 'history ' + str(i), 'history-' + str(i)) for i in range(125)]
        generation = self.store.events(self.alice)['generation']
        first = self.store.history(self.alice, 'public', generation=generation)
        second = self.store.history(self.alice, 'public', first['next_before'], generation)
        third = self.store.history(self.alice, 'public', second['next_before'], generation)
        self.assertTrue(first['more'] and second['more'])
        self.assertFalse(third['more'])
        self.assertEqual([m['id'] for m in third['messages'] + second['messages'] + first['messages']], [m['id'] for m in created])
        with self.assertRaises(Conflict):
            self.store.history(self.alice, 'public', first['next_before'])

    def test_history_obeys_current_permissions_filters_and_redacts_deleted_bodies(self):
        secret = self.store.create(self.alice, 'private', 'private history', 'private-history')
        with self.assertRaises(Denied):
            self.store.history(self.bob, 'private')
        self.store.create(self.bob, 'public', 'muted history', 'muted-history')
        deleted = self.store.create(self.alice, 'public', 'old body', 'deleted-history')
        generation = self.store.events(self.alice)['generation']
        self.store.delete(self.alice, deleted['id'], 1, 'delete-history')
        page = self.store.history(self.alice, 'public', generation=generation)
        redacted = next(m for m in page['messages'] if m['id'] == deleted['id'])
        self.assertEqual(redacted['body'], '')
        self.assertTrue(redacted['deleted'])
        self.store.set_filter(self.alice, self.bob.origin, 'forever')
        with self.assertRaises(Conflict):
            self.store.history(self.alice, 'public', generation=generation)
        page = self.store.history(self.alice, 'public')
        self.assertNotIn('muted history', json.dumps(page))
        self.assertNotIn(secret['id'], json.dumps(page))
        for cursor, limit in ((-1, 50), (True, 50), (0, 51), (0, 0)):
            with self.assertRaises(ValueError):
                self.store.history(self.alice, 'public', cursor, limit=limit)


if __name__ == "__main__":
    unittest.main()
