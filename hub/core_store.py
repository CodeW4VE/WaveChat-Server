"""Durable native messages. Callers supply W4VE-verified actors and live policy.

This is a domain store, not an authentication endpoint. Neither a player name
nor a JSON Actor from a client is trusted identity. No default allow policy.
"""
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
import secrets
import sqlite3
import time
import uuid


class Denied(Exception):
    pass


class Conflict(Exception):
    pass


DISCORD_ORIGIN = "discord"


@dataclass(frozen=True)
class Actor:
    community: str
    subject: str
    name: str
    origin: str
    credential: str = field(default="", repr=False, compare=False)
    connection: str = ""


@dataclass(frozen=True)
class BridgeActor(Actor):
    """Somebody talking in the community's Discord bridge channel.

    Vouched for by the hub's own bridge, which holds the bot token and is
    the only thing Discord tells who wrote what. It may read and publish;
    it never moderates, and it never speaks for a Minecraft account.
    """


@dataclass(frozen=True)
class SystemActor(Actor):
    """A paired server saying something about itself: who joined, who died,
    that it started. Its subject is `server:<instance>`; it can only publish
    where that server already shares the channel."""


@dataclass(frozen=True)
class VouchedActor(Actor):
    """A player the hub itself verified some other way (an upload carries a
    Mojang or server-vouched proof), speaking on the server they are on.
    Publishes only where that server shares the channel; nothing more."""


@dataclass(frozen=True)
class CapturedActor(Actor):
    """Internal journal reference, never a public bearer/player session."""
    epoch: str = ""
    boot: str = ""
    event_id: str = ""
    owner: str = ""
    channel: str = ""
    body: str = ""
    occurred: int = 0
    signature_sha256: str = ""

    def nonce(self):
        # Journal epoch is a lookup fence, not event identity. Restoring the
        # same boot/event under another epoch must not duplicate the message.
        return hashlib.sha256(encoded(["game-capture", self.community, self.boot,
                                       self.event_id, self.channel]).encode()).hexdigest()


def encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False)


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value):
        raise ValueError("invalid identifier")
    return value


def connection_context(value):
    if not isinstance(value, str) or (value and not re.fullmatch(r"[0-9a-f]{32}", value)):
        raise ValueError("invalid connection context")
    return value


def connected_contexts(value, players=None, *, complete=False):
    if value is None:
        if complete:
            raise ValueError("connected contexts must be an object")
        return {}
    if not isinstance(value, dict) or len(value) > 100:
        raise ValueError("invalid connected contexts")
    for player, context in value.items():
        if not isinstance(player, str) or not re.fullmatch(r"[0-9a-f]{32}", player) or not connection_context(context):
            raise ValueError("invalid connected contexts")
        if players is not None and player not in players:
            raise ValueError("connection outside supplied roster")
    if complete and set(value) != set(players):
        raise ValueError("every connected player requires its context")
    return dict(value)


class CoreStore:
    def __init__(self, path, community, authorize, policy_revision):
        self.path = Path(path)
        self.community = identifier(community)
        if not callable(authorize) or not callable(policy_revision):
            raise TypeError("live authorization and revision providers required")
        self.authorize = authorize
        self.policy_revision = policy_revision
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS core_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS core_channels (id TEXT PRIMARY KEY, title TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS core_bindings (
                    id TEXT PRIMARY KEY, channel TEXT NOT NULL REFERENCES core_channels(id),
                    target TEXT NOT NULL, kinds TEXT NOT NULL,
                    delivery_mode TEXT NOT NULL DEFAULT 'reliable', delivery_ttl INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS core_messages (
                    id TEXT PRIMARY KEY, channel TEXT NOT NULL REFERENCES core_channels(id),
                    subject TEXT NOT NULL, name TEXT NOT NULL, origin TEXT NOT NULL,
                    body TEXT NOT NULL, reply_to TEXT REFERENCES core_messages(id),
                    created_ms INTEGER NOT NULL, revision INTEGER NOT NULL, deleted INTEGER NOT NULL);
                CREATE INDEX IF NOT EXISTS core_history ON core_messages(channel, created_ms);
                CREATE TABLE IF NOT EXISTS core_provenance (
                    message TEXT PRIMARY KEY REFERENCES core_messages(id), payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS core_reactions (
                    message TEXT REFERENCES core_messages(id), subject TEXT NOT NULL, emoji TEXT NOT NULL,
                    PRIMARY KEY(message, subject, emoji));
                CREATE TABLE IF NOT EXISTS core_events (
                    cursor INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT NOT NULL,
                    kind TEXT NOT NULL, message TEXT NOT NULL, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS core_nonces (
                    subject TEXT NOT NULL, nonce TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    response TEXT NOT NULL, PRIMARY KEY(subject, nonce));
                CREATE TABLE IF NOT EXISTS core_outbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, event INTEGER NOT NULL REFERENCES core_events(cursor),
                    binding TEXT NOT NULL REFERENCES core_bindings(id) ON DELETE CASCADE,
                    delivered INTEGER NOT NULL DEFAULT 0, enqueued_ms INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(event, binding));
                CREATE TABLE IF NOT EXISTS core_delivery_leases (
                    delivery INTEGER PRIMARY KEY REFERENCES core_outbox(id) ON DELETE CASCADE,
                    owner TEXT NOT NULL, digest TEXT NOT NULL, expires INTEGER NOT NULL,
                    players TEXT NOT NULL, contexts TEXT NOT NULL DEFAULT '{}');
                CREATE TABLE IF NOT EXISTS core_delivery_receipts (
                    delivery INTEGER PRIMARY KEY REFERENCES core_outbox(id) ON DELETE CASCADE,
                    owner TEXT NOT NULL, digest TEXT NOT NULL, players TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS core_filters (
                    subject TEXT NOT NULL, receiving TEXT NOT NULL, origin TEXT NOT NULL,
                    permanent INTEGER NOT NULL, PRIMARY KEY(subject,receiving,origin));
                CREATE TABLE IF NOT EXISTS core_delivery_scan (target TEXT PRIMARY KEY,cursor INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS core_delivery_audiences (
                    delivery INTEGER PRIMARY KEY REFERENCES core_outbox(id) ON DELETE CASCADE,
                    players TEXT NOT NULL, contexts TEXT NOT NULL DEFAULT '{}');
                CREATE TABLE IF NOT EXISTS core_delivery_outcomes (
                    delivery INTEGER PRIMARY KEY REFERENCES core_outbox(id) ON DELETE CASCADE,
                    reason TEXT NOT NULL, settled_ms INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS core_session_filters (
                    subject TEXT NOT NULL, receiving TEXT NOT NULL, connection TEXT NOT NULL, origin TEXT NOT NULL,
                    PRIMARY KEY(subject,receiving,connection,origin));
            """)
            db.execute("BEGIN IMMEDIATE")
            current = dict(db.execute("SELECT key, value FROM core_meta"))
            if current and (current.get("schema") != "1" or current.get("community") != self.community):
                raise Conflict("database belongs to another community or schema")
            columns = {row[1] for row in db.execute("PRAGMA table_info(core_bindings)")}
            if "delivery_mode" not in columns:
                db.execute("ALTER TABLE core_bindings ADD COLUMN delivery_mode TEXT NOT NULL DEFAULT 'reliable'")
            if "delivery_ttl" not in columns:
                db.execute("ALTER TABLE core_bindings ADD COLUMN delivery_ttl INTEGER NOT NULL DEFAULT 0")
            if "enqueued_ms" not in {row[1] for row in db.execute("PRAGMA table_info(core_outbox)")}:
                db.execute("ALTER TABLE core_outbox ADD COLUMN enqueued_ms INTEGER NOT NULL DEFAULT 0")
            for table in ("core_delivery_leases", "core_delivery_audiences"):
                if "contexts" not in {row[1] for row in db.execute("PRAGMA table_info(" + table + ")")}:
                    db.execute("ALTER TABLE " + table + " ADD COLUMN contexts TEXT NOT NULL DEFAULT '{}'")
            if not current:
                db.executemany("INSERT INTO core_meta VALUES (?, ?)",
                               [("schema", "1"), ("community", self.community), ("epoch", uuid.uuid4().hex)])

    @contextmanager
    def _db(self):
        db = sqlite3.connect(str(self.path), timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def _allowed(self, actor, channel, operation):
        if isinstance(actor, VouchedActor):
            return (actor.community == self.community and actor.subject.startswith("minecraft:")
                    and operation in ("chat.read", "chat.publish") and self._shares(actor.origin, channel))
        if isinstance(actor, SystemActor):
            return (actor.community == self.community and actor.subject == "server:" + actor.origin
                    and operation in ("chat.read", "chat.publish") and self._shares(actor.origin, channel))
        if isinstance(actor, BridgeActor):
            # Editing and deleting only reach its own messages: _mutate
            # requires the subject to match, and it never gets chat.moderate.
            return (actor.community == self.community and actor.origin == DISCORD_ORIGIN
                    and actor.subject.startswith("discord:")
                    and operation in ("chat.read", "chat.publish", "chat.edit", "chat.delete", "chat.react"))
        return (isinstance(actor, Actor) and actor.community == self.community
                and self.authorize(actor, channel, operation) is True)

    def _shares(self, instance, channel):
        with self._db() as db:
            return db.execute("SELECT 1 FROM core_bindings WHERE target=? AND channel=?",
                              (instance, channel)).fetchone() is not None

    def created_after(self, sequence, limit=100):
        """New messages in arrival order, for the Discord bridge: [(sequence, row)].

        Trusted and internal (the bridge filters by its own channel); never a
        player route. Edits and deletions are not part of this feed.
        """
        with self._db() as db:
            rows = db.execute("SELECT *,rowid AS sequence FROM core_messages WHERE rowid>? "
                              "ORDER BY rowid LIMIT ?", (int(sequence), int(limit))).fetchall()
            return [(row["sequence"], dict(row)) for row in rows]

    def events_after(self, cursor, limit=100):
        """created/edited/deleted, in order, for the Discord bridge: [(cursor, kind, message)].

        Trusted and internal, like created_after; reactions are left out."""
        with self._db() as db:
            rows = db.execute("SELECT cursor,kind,payload FROM core_events WHERE cursor>? "
                              "AND kind IN ('created','edited','deleted','reaction') ORDER BY cursor LIMIT ?",
                              (int(cursor), int(limit))).fetchall()
            return [(row["cursor"], row["kind"], json.loads(row["payload"])) for row in rows]

    def game_reactions(self, message_id):
        """Emojis somebody in the game (not in Discord) reacted with. Internal."""
        with self._db() as db:
            return {row["emoji"] for row in db.execute(
                "SELECT DISTINCT emoji FROM core_reactions WHERE message=? AND subject NOT LIKE 'discord:%'",
                (message_id,))}

    def quote_of(self, message_id):
        """(name, body) of a line, for a reply's header in Discord. Internal."""
        with self._db() as db:
            row = db.execute("SELECT name, body, deleted FROM core_messages WHERE id=?", (message_id,)).fetchone()
            return None if row is None or row["deleted"] else (row["name"], row["body"])

    def revision_of(self, message_id):
        """Current revision of a message, or None. Internal, for the bridge."""
        with self._db() as db:
            row = db.execute("SELECT revision FROM core_messages WHERE id=?", (message_id,)).fetchone()
            return row["revision"] if row else None

    def last_event(self):
        with self._db() as db:
            return db.execute("SELECT COALESCE(MAX(cursor),0) FROM core_events").fetchone()[0]

    def last_sequence(self):
        with self._db() as db:
            return db.execute("SELECT COALESCE(MAX(rowid),0) FROM core_messages").fetchone()[0]

    def _require(self, db, actor, channel, operation):
        if (not self._allowed(actor, channel, "chat.read")
                or not self._allowed(actor, channel, operation)
                or not db.execute("SELECT 1 FROM core_channels WHERE id=?", (channel,)).fetchone()):
            raise Denied("operation not allowed")

    def configure_channel(self, channel, title):
        """Operator-only control plane; never expose as a player operation."""
        identifier(channel)
        if not isinstance(title, str) or not 1 <= len(title) <= 128:
            raise ValueError("invalid title")
        with self._db() as db:
            db.execute("INSERT INTO core_channels VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET title=excluded.title",
                       (channel, title))

    def channels(self, actor):
        """Only channels visible under current policy; no hidden names/IDs leak."""
        if not isinstance(actor, Actor) or actor.community != self.community:
            raise Denied("community unavailable")
        self.policy_revision(actor)
        with self._db() as db:
            return [{"id": row["id"], "name": row["title"],
                     "publish": self._allowed(actor, row["id"], "chat.publish"),
                     "moderate": self._allowed(actor, row["id"], "chat.moderate")}
                    for row in db.execute("SELECT * FROM core_channels ORDER BY title,id")
                    if self._allowed(actor, row["id"], "chat.read")]

    def filters(self, actor):
        self.policy_revision(actor)
        if not isinstance(actor, Actor) or actor.community != self.community:
            raise Denied("verified player required")
        with self._db() as db:
            return {"filters": self._preferences(db, actor)}

    @staticmethod
    def _preferences(db, actor):
        context = connection_context(actor.connection)
        selected = {row["origin"]: bool(row["permanent"]) for row in db.execute(
            "SELECT origin,permanent FROM core_filters WHERE subject=? AND receiving=? AND (permanent=1 OR ?='')",
            (actor.subject, actor.origin, context))}
        if context:
            for row in db.execute("SELECT origin FROM core_session_filters WHERE subject=? AND receiving=? AND connection=?",
                                  (actor.subject, actor.origin, context)):
                selected.setdefault(row["origin"], False)
        return [{"origin": origin, "permanent": selected[origin]} for origin in sorted(selected)]

    def set_filter(self, actor, origin, mode):
        self.policy_revision(actor)
        if not isinstance(actor, Actor) or actor.community != self.community:
            raise Denied("verified player required")
        identifier(origin)
        context = connection_context(actor.connection)
        if origin == actor.origin or mode not in ("session", "forever", "on"):
            raise ValueError("invalid origin preference")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if mode == "on":
                db.execute("DELETE FROM core_filters WHERE subject=? AND receiving=? AND origin=?",
                           (actor.subject, actor.origin, origin))
                db.execute("DELETE FROM core_session_filters WHERE subject=? AND receiving=? AND connection=? AND origin=?",
                           (actor.subject, actor.origin, context, origin))
            else:
                current = self._preferences(db, actor)
                if origin not in {item["origin"] for item in current} and len(current) >= 64:
                    raise Conflict("origin preference limit reached")
                if context and mode == "session":
                    exists = db.execute("SELECT 1 FROM core_session_filters WHERE subject=? AND receiving=? AND connection=? AND origin=?",
                                        (actor.subject, actor.origin, context, origin)).fetchone()
                    if not exists and db.execute("SELECT COUNT(*) FROM core_session_filters WHERE subject=? AND receiving=?",
                                                 (actor.subject, actor.origin)).fetchone()[0] >= 4096:
                        raise Conflict("old connection preferences require lifecycle cleanup")
                    db.execute("INSERT OR IGNORE INTO core_session_filters VALUES (?,?,?,?)",
                               (actor.subject, actor.origin, context, origin))
                else:
                    db.execute("INSERT INTO core_filters VALUES (?,?,?,?) ON CONFLICT(subject,receiving,origin) DO UPDATE SET permanent=MAX(permanent,excluded.permanent)",
                               (actor.subject, actor.origin, origin, int(mode == "forever")))
                    if mode == "forever":
                        db.execute("DELETE FROM core_session_filters WHERE subject=? AND receiving=? AND connection=? AND origin=?",
                                   (actor.subject, actor.origin, context, origin))
        return self.filters(actor)

    def clear_temporary_filters(self, receiving, player=None, connection=""):
        """Trusted companion lifecycle only: exact receiving instance, optional leaving UUID."""
        identifier(receiving)
        connection_context(connection)
        if connection and player is None:
            raise ValueError("connection cleanup requires its player UUID")
        with self._db() as db:
            if player is None:
                db.execute("DELETE FROM core_filters WHERE receiving=? AND permanent=0", (receiving,))
            else:
                if not isinstance(player, str) or not re.fullmatch(r"[0-9a-f]{32}", player):
                    raise ValueError("invalid leaving player UUID")
                if connection:
                    db.execute("DELETE FROM core_session_filters WHERE receiving=? AND subject=? AND connection=?",
                               (receiving, "minecraft:" + player, connection))
                else:
                    db.execute("DELETE FROM core_filters WHERE receiving=? AND subject=? AND permanent=0",
                               (receiving, "minecraft:" + player))
        return {"cleared": True}

    @staticmethod
    def _muted(db, subject, receiving, origin, context=""):
        connection_context(context)
        return (db.execute("SELECT 1 FROM core_filters WHERE subject=? AND receiving=? AND origin=? AND (permanent=1 OR ?='')",
                           (subject, receiving, origin, context)).fetchone() is not None
                or (bool(context) and db.execute("SELECT 1 FROM core_session_filters WHERE subject=? AND receiving=? AND origin=? AND connection=?",
                                                (subject, receiving, origin, context)).fetchone() is not None))

    def _recipient_preferences(self, db, target, origin, players, contexts=None):
        return [player for player in players if not self._muted(db, "minecraft:" + player, target, origin, (contexts or {}).get(player, ""))]

    def configure_binding(self, binding, channel, target, kinds, *, delivery_mode="reliable", delivery_ttl=0, migrate_delivery=False):
        """Trusted adapter routes; permission/audience revalidation is also required at delivery."""
        identifier(binding)
        identifier(target)
        kinds = sorted(set(kinds))
        if not kinds or not set(kinds) <= {"created", "edited", "deleted", "reaction"}:
            raise ValueError("invalid binding events")
        if (delivery_mode not in ("live", "reliable") or type(delivery_ttl) is not int
                or type(migrate_delivery) is not bool
                or (delivery_mode == "reliable" and delivery_ttl != 0)
                or (delivery_mode == "live" and not 5 <= delivery_ttl <= 300)):
            raise ValueError("invalid trusted delivery policy")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT channel,target,kinds,delivery_mode,delivery_ttl FROM core_bindings WHERE id=?", (binding,)).fetchone()
            if previous and tuple(previous)[:3] != (channel, target, encoded(kinds)):
                raise Conflict("replace binding explicitly; pending delivery must not change audience")
            if previous and tuple(previous)[3:] != (delivery_mode, delivery_ttl) and not migrate_delivery:
                raise Conflict("delivery policy migration requires an explicit operator action")
            db.execute("""INSERT INTO core_bindings(id,channel,target,kinds,delivery_mode,delivery_ttl)
                VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET delivery_mode=excluded.delivery_mode,delivery_ttl=excluded.delivery_ttl""",
                       (binding, channel, target, encoded(kinds), delivery_mode, delivery_ttl))

    def _message(self, db, message_id, subject=None):
        row = db.execute("SELECT *,rowid AS sequence FROM core_messages WHERE id=?", (message_id,)).fetchone()
        if row is None:
            raise Denied("message unavailable")
        message = dict(row)
        message["community"] = self.community
        message["deleted"] = bool(message["deleted"])
        provenance = db.execute("SELECT payload FROM core_provenance WHERE message=?", (message_id,)).fetchone()
        # Old messages are never retrospectively attributed to a game capture.
        message["provenance"] = json.loads(provenance[0]) if provenance else {"kind": "unattributed"}
        reactions = db.execute("SELECT emoji,subject FROM core_reactions WHERE message=? ORDER BY emoji,subject",
                               (message_id,)).fetchall()
        counts, own = {}, []
        for reaction in reactions:
            counts[reaction["emoji"]] = counts.get(reaction["emoji"], 0) + 1
            if reaction["subject"] == subject:
                own.append(reaction["emoji"])
        message["reactions"], message["own_reactions"] = counts, own
        return message

    def get(self, actor, message_id):
        identifier(message_id)
        if not isinstance(actor, Actor):
            raise Denied("verified actor required")
        with self._db() as db:
            message = self._message(db, message_id, actor.subject)
            self._require(db, actor, message["channel"], "chat.read")
            if self._muted(db, actor.subject, actor.origin, message["origin"], actor.connection):
                raise Denied("message hidden by player preference")
            return message

    def _mutate(self, actor, nonce, operation, payload, action):
        if not isinstance(actor, Actor):
            raise Denied("verified actor required")
        identifier(actor.subject)
        identifier(actor.origin)
        connection_context(actor.connection)
        if not isinstance(actor.name, str) or not 1 <= len(actor.name) <= 64:
            raise ValueError("invalid actor display name")
        if not isinstance(nonce, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", nonce):
            raise ValueError("invalid nonce")
        fingerprint = hashlib.sha256(encoded([operation, payload]).encode()).hexdigest()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            channel = payload.get("channel")
            if channel is None:
                message = self._message(db, payload["id"])
                channel = message["channel"]
                if self._muted(db, actor.subject, actor.origin, message["origin"], actor.connection):
                    raise Denied("message hidden by player preference")
            self._require(db, actor, channel, operation)
            if operation in ("chat.edit", "chat.delete"):
                owner = self._message(db, payload["id"])["subject"]
                if owner != actor.subject and not self._allowed(actor, channel, "chat.moderate"):
                    raise Denied("cannot mutate another actor")
            old = db.execute("SELECT fingerprint,response FROM core_nonces WHERE subject=? AND nonce=?",
                             (actor.subject, nonce)).fetchone()
            if old:
                if old["fingerprint"] != fingerprint:
                    raise Conflict("nonce already used for another operation")
                # Replays do not resurrect a body subsequently edited/deleted.
                return self._message(db, json.loads(old["response"])["id"], actor.subject)
            message_id = action(db)
            response = self._message(db, message_id, actor.subject)
            db.execute("INSERT INTO core_nonces VALUES (?, ?, ?, ?)",
                       (actor.subject, nonce, fingerprint, encoded(response)))
            return response

    def _emit(self, db, kind, message_id, already_delivered_to=None):
        message = self._message(db, message_id)
        message.pop("own_reactions")
        cursor = db.execute("INSERT INTO core_events(channel,kind,message,payload) VALUES (?,?,?,?)",
                            (message["channel"], kind, message_id, encoded(message))).lastrowid
        for binding in db.execute("SELECT * FROM core_bindings WHERE channel=?", (message["channel"],)):
            if kind in json.loads(binding["kinds"]) and binding["target"] != already_delivered_to:
                db.execute("INSERT INTO core_outbox(event,binding,enqueued_ms) VALUES (?,?,?)",
                           (cursor, binding["id"], int(time.time() * 1000)))

    def create(self, actor, channel, body, nonce, reply_to=None, *, already_delivered=False):
        if isinstance(actor, CapturedActor) and (
                channel != actor.channel or body != actor.body or nonce != actor.nonce()
                or reply_to is not None or already_delivered is not True):
            raise Denied("capture content and delivery must match the verified event")
        if type(already_delivered) is not bool:
            raise ValueError("invalid trusted delivery flag")
        identifier(channel)
        if reply_to is not None:
            identifier(reply_to)
        if not isinstance(body, str) or not body.strip() or len(body) > 8000:
            raise ValueError("invalid message body")
        payload = {"channel": channel, "body": body, "reply_to": reply_to}
        def action(db):
            if reply_to is not None:
                parent = self._message(db, reply_to)
                if parent["channel"] != channel or parent["deleted"]:
                    raise Denied("reply target unavailable")
                if self._muted(db, actor.subject, actor.origin, parent["origin"], actor.connection):
                    raise Denied("reply target hidden by player preference")
                self._require(db, actor, parent["channel"], "chat.read")
            mid = "m_" + uuid.uuid4().hex
            db.execute("INSERT INTO core_messages VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (mid, channel, actor.subject, actor.name, actor.origin, body, reply_to,
                        actor.occurred * 1000 if isinstance(actor, CapturedActor) else int(time.time() * 1000), 1, 0))
            provenance = {"kind": "native"}
            if isinstance(actor, CapturedActor):
                provenance = {"kind": "game-capture", "boot": actor.boot, "event": actor.event_id,
                              "connection": actor.connection, "signature_sha256": actor.signature_sha256}
            db.execute("INSERT INTO core_provenance VALUES (?,?)", (mid, encoded(provenance)))
            self._emit(db, "created", mid, already_delivered_to=actor.origin if already_delivered else None)
            return mid
        return self._mutate(actor, nonce, "chat.publish", payload, action)

    def edit(self, actor, message_id, body, revision, nonce):
        identifier(message_id)
        if not isinstance(body, str) or not body.strip() or len(body) > 8000 or type(revision) is not int:
            raise ValueError("invalid edit")
        def action(db):
            current = self._message(db, message_id)
            if current["subject"] != actor.subject and not self._allowed(actor, current["channel"], "chat.moderate"):
                raise Denied("cannot edit another actor")
            if current["deleted"] or current["revision"] != revision:
                raise Conflict("message revision changed")
            db.execute("UPDATE core_messages SET body=?,revision=revision+1 WHERE id=?", (body, message_id))
            self._emit(db, "edited", message_id)
            return message_id
        return self._mutate(actor, nonce, "chat.edit", {"id": message_id, "body": body, "revision": revision}, action)

    def delete(self, actor, message_id, revision, nonce):
        identifier(message_id)
        if type(revision) is not int:
            raise ValueError("invalid revision")
        def action(db):
            current = self._message(db, message_id)
            if current["subject"] != actor.subject and not self._allowed(actor, current["channel"], "chat.moderate"):
                raise Denied("cannot delete another actor")
            if current["deleted"] or current["revision"] != revision:
                raise Conflict("message revision changed")
            db.execute("UPDATE core_messages SET body='',deleted=1,revision=revision+1 WHERE id=?", (message_id,))
            db.execute("DELETE FROM core_reactions WHERE message=?", (message_id,))
            db.execute("DELETE FROM core_outbox WHERE delivered=0 AND event IN (SELECT cursor FROM core_events WHERE message=?)",
                       (message_id,))
            self._emit(db, "deleted", message_id)
            return message_id
        return self._mutate(actor, nonce, "chat.delete", {"id": message_id, "revision": revision}, action)

    def react(self, actor, message_id, emoji, active, nonce):
        identifier(message_id)
        if not isinstance(emoji, str) or not 1 <= len(emoji) <= 64 or type(active) is not bool:
            raise ValueError("invalid reaction")
        def action(db):
            current = self._message(db, message_id)
            if current["deleted"]:
                raise Conflict("message deleted")
            had = db.execute("SELECT 1 FROM core_reactions WHERE message=? AND subject=? AND emoji=?",
                             (message_id, actor.subject, emoji)).fetchone() is not None
            if had != active:
                if active:
                    if emoji not in current["reactions"] and len(current["reactions"]) >= 12:
                        raise Conflict("reaction limit reached")
                    db.execute("INSERT INTO core_reactions VALUES (?,?,?)", (message_id, actor.subject, emoji))
                else:
                    db.execute("DELETE FROM core_reactions WHERE message=? AND subject=? AND emoji=?",
                               (message_id, actor.subject, emoji))
                db.execute("UPDATE core_messages SET revision=revision+1 WHERE id=?", (message_id,))
                self._emit(db, "reaction", message_id)
            return message_id
        return self._mutate(actor, nonce, "chat.react", {"id": message_id, "emoji": emoji, "active": active}, action)

    def _view_epoch(self, db, actor):
        epoch = db.execute("SELECT value FROM core_meta WHERE key='epoch'").fetchone()[0]
        preferences = self._preferences(db, actor)
        revision = hashlib.sha256(encoded([str(self.policy_revision(actor)), actor.connection, preferences]).encode()).hexdigest()[:16]
        return epoch + ':' + revision, preferences

    def history(self, actor, channel, before=0, generation='', limit=50):
        """Bounded channel history under current grants/preferences, never old event bodies."""
        if not isinstance(actor, Actor) or actor.community != self.community:
            raise Denied('community unavailable')
        identifier(channel)
        if (type(before) is not int or not 0 <= before <= 2 ** 53 - 1
                or type(limit) is not int or not 1 <= limit <= 50
                or not isinstance(generation, str) or len(generation) > 256):
            raise ValueError('invalid history cursor/limit')
        with self._db() as db:
            db.execute('BEGIN')
            self._require(db, actor, channel, 'chat.read')
            epoch, preferences = self._view_epoch(db, actor)
            if (generation and generation != epoch) or (before and not generation):
                raise Conflict('refresh the authorized view before paging')
            hidden = [item['origin'] for item in preferences]
            clause = ' AND origin NOT IN (' + ','.join('?' for _ in hidden) + ')' if hidden else ''
            older = ' AND rowid<?' if before else ''
            parameters = (channel, *hidden, *((before,) if before else ()), limit + 1)
            rows = list(db.execute('SELECT id,rowid AS sequence FROM core_messages WHERE channel=?' + clause + older +
                                   ' ORDER BY rowid DESC LIMIT ?', parameters))
            messages = [self._message(db, row['id'], actor.subject) for row in reversed(rows[:limit])]
            cursor = db.execute('SELECT COALESCE(MAX(cursor),0) FROM core_events').fetchone()[0]
            self._require(db, actor, channel, 'chat.read')
            if self._view_epoch(db, actor)[0] != epoch:
                raise Conflict('authorization changed while reading history')
            return {'channel': channel, 'generation': epoch, 'cursor': cursor, 'before': before,
                    'next_before': messages[0]['sequence'] if messages else 0,
                    'more': len(rows) > limit, 'messages': messages}

    def events(self, actor, cursor=0, generation="", limit=100):
        if not isinstance(actor, Actor) or actor.community != self.community:
            raise Denied("community unavailable")
        if type(cursor) is not int or cursor < 0 or type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError("invalid event cursor/limit")
        with self._db() as db:
            epoch, preferences = self._view_epoch(db, actor)
            latest = db.execute("SELECT COALESCE(MAX(cursor),0) FROM core_events").fetchone()[0]
            reset = generation != epoch or cursor > latest
            if reset:
                messages = []
                allowed = [row[0] for row in db.execute("SELECT id FROM core_channels")
                           if self._allowed(actor, row[0], "chat.read")]
                if allowed:
                    placeholders = ",".join("?" for _ in allowed)
                    hidden = [item["origin"] for item in preferences]
                    preference_clause = " AND origin NOT IN (" + ",".join("?" for _ in hidden) + ")" if hidden else ""
                    for row in db.execute("SELECT id FROM core_messages WHERE channel IN (" + placeholders
                                          + ")" + preference_clause + " ORDER BY rowid DESC LIMIT ?",
                                          (*allowed, *hidden, limit)):
                        messages.append(self._message(db, row["id"], actor.subject))
                return {"generation": epoch, "cursor": latest, "reset": True, "messages": list(reversed(messages)), "events": []}
            events, scanned = [], cursor
            for row in db.execute("SELECT * FROM core_events WHERE cursor>? ORDER BY cursor LIMIT ?", (cursor, 1000)):
                scanned = row["cursor"]
                if self._allowed(actor, row["channel"], "chat.read"):
                    event = dict(row)
                    # Cursor records changes, while the view carries current
                    # state. A late reader never recovers a deleted old body.
                    event["payload"] = self._message(db, row["message"], actor.subject)
                    if self._muted(db, actor.subject, actor.origin, event["payload"]["origin"], actor.connection):
                        continue
                    events.append(event)
                    if len(events) == limit:
                        break
            return {"generation": epoch, "cursor": scanned, "reset": False, "messages": [], "events": events}

    def pending(self, limit=100):
        """Internal delivery API only. Adapters must reauthorize each destination."""
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError("invalid limit")
        with self._db() as db:
            rows = db.execute("""SELECT o.id,o.binding,b.target,e.kind,e.message,e.payload
                FROM core_outbox o JOIN core_bindings b ON b.id=o.binding
                JOIN core_events e ON e.cursor=o.event WHERE o.delivered=0 ORDER BY o.id LIMIT ?""", (limit,))
            return [{**dict(row), "payload": json.loads(row["payload"])} for row in rows]

    def acknowledge(self, delivery):
        """Internal; acknowledge only after a confirmed or reconciled delivery."""
        if type(delivery) is not int or delivery < 1:
            raise ValueError("invalid delivery id")
        with self._db() as db:
            db.execute("UPDATE core_outbox SET delivered=1 WHERE id=?", (delivery,))

    def claim_deliveries(self, target, recipients, *, now=None, limit=20, contexts=None):
        """Trusted transport only: recipient provider must consult live W4VE policy.

        A lease is scoped to one target and one delivery; only its digest persists.
        Reliable destinations retain empty audiences; live destinations settle
        empty/filtered/expired delivery without replaying it after unmute.
        Delivery is at least once while eligible: the
        receiving adapter must deduplicate the durable delivery ID per player.
        """
        identifier(target)
        contexts = connected_contexts(contexts)
        if not callable(recipients) or type(limit) is not int or not 1 <= limit <= 20:
            raise ValueError("invalid delivery claim")
        now = int(time.time()) if now is None else now
        if type(now) is not int or now < 0:
            raise ValueError("invalid delivery clock")
        claimed = []
        deadline = time.monotonic() + 2
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            cursor_row = db.execute("SELECT cursor FROM core_delivery_scan WHERE target=?", (target,)).fetchone()
            cursor = cursor_row[0] if cursor_row else 0
            query = """SELECT o.id,o.enqueued_ms,b.channel,b.delivery_mode,b.delivery_ttl,e.kind,e.message FROM core_outbox o
                JOIN core_bindings b ON b.id=o.binding JOIN core_events e ON e.cursor=o.event
                LEFT JOIN core_delivery_leases l ON l.delivery=o.id
                WHERE o.delivered=0 AND b.target=? AND o.id>? AND (l.delivery IS NULL OR l.expires<=?)
                ORDER BY o.id LIMIT 100"""
            rows = db.execute(query, (target, cursor, now)).fetchall()
            if not rows and cursor:
                cursor = 0
                rows = db.execute(query, (target, cursor, now)).fetchall()
            authorized = {}
            for row in rows:
                if time.monotonic() >= deadline:
                    break
                cursor = row["id"]
                live = row["delivery_mode"] == "live"
                live_expires = row["enqueued_ms"] // 1000 + row["delivery_ttl"] if live else now + 30
                if live and (row["enqueued_ms"] <= 0 or live_expires <= now):
                    self._settle_delivery(db, row["id"], "expired", now)
                    continue
                if row["channel"] not in authorized:
                    players = recipients(row["channel"])
                    if (not isinstance(players, list) or len(players) > 100
                            or any(not isinstance(p, str) or not re.fullmatch(r"[0-9a-f]{32}", p) for p in players)):
                        raise ValueError("invalid authorized recipients")
                    authorized[row["channel"]] = sorted(set(players))
                message = self._message(db, row["message"])
                players = self._recipient_preferences(db, target, message["origin"], authorized[row["channel"]], contexts)
                if live:
                    frozen = db.execute("SELECT players,contexts FROM core_delivery_audiences WHERE delivery=?", (row["id"],)).fetchone()
                    if frozen:
                        original = json.loads(frozen["players"])
                        original_contexts = json.loads(frozen["contexts"])
                        players = [player for player in players if player in original
                                   and contexts.get(player, "") == original_contexts.get(player, "")]
                    else:
                        db.execute("INSERT INTO core_delivery_audiences(delivery,players,contexts) VALUES (?,?,?)",
                                   (row["id"], encoded(players), encoded({p: contexts[p] for p in players if p in contexts})))
                if not players:
                    if live:
                        self._settle_delivery(db, row["id"], "no_recipients", now)
                    continue
                lease = secrets.token_urlsafe(32)
                lease_expires = min(now + (10 if live else 30), live_expires)
                lease_contexts = {p: contexts[p] for p in players if p in contexts}
                db.execute("INSERT OR REPLACE INTO core_delivery_leases(delivery,owner,digest,expires,players,contexts) VALUES (?,?,?,?,?,?)",
                           (row["id"], target, hashlib.sha256(lease.encode()).hexdigest(), lease_expires, encoded(players), encoded(lease_contexts)))
                claimed.append({"id": row["id"], "lease": lease, "expires": lease_expires,
                                "players": players, "contexts": lease_contexts, "kind": row["kind"],
                                "payload": message})
                if len(claimed) == limit:
                    break
            db.execute("INSERT INTO core_delivery_scan VALUES (?,?) ON CONFLICT(target) DO UPDATE SET cursor=excluded.cursor",
                       (target, cursor))
        return claimed

    @staticmethod
    def _settle_delivery(db, delivery, reason, now):
        db.execute("UPDATE core_outbox SET delivered=1 WHERE id=?", (delivery,))
        db.execute("DELETE FROM core_delivery_leases WHERE delivery=?", (delivery,))
        db.execute("INSERT OR REPLACE INTO core_delivery_outcomes VALUES (?,?,?)", (delivery, reason, now * 1000))

    def receipt_delivery(self, target, delivery, lease, players, *, now=None):
        """Accept the full processed roster (shown or safely skipped); repeats are idempotent."""
        identifier(target)
        if (type(delivery) is not int or delivery < 1 or not isinstance(lease, str)
                or not 1 <= len(lease) <= 128 or not isinstance(players, list)
                or not 1 <= len(players) <= 100
                or any(not isinstance(p, str) or not re.fullmatch(r"[0-9a-f]{32}", p) for p in players)
                or len(set(players)) != len(players)):
            raise ValueError("invalid delivery receipt")
        now = int(time.time()) if now is None else now
        if type(now) is not int or now < 0:
            raise ValueError("invalid delivery clock")
        digest, roster = hashlib.sha256(lease.encode()).hexdigest(), encoded(sorted(players))
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            confirmed = db.execute("SELECT * FROM core_delivery_receipts WHERE delivery=?", (delivery,)).fetchone()
            if confirmed:
                if (confirmed["owner"], confirmed["digest"], confirmed["players"]) != (target, digest, roster):
                    raise Denied("delivery receipt unavailable")
                return {"acknowledged": True}
            claim = db.execute("""SELECT l.* FROM core_delivery_leases l JOIN core_outbox o ON o.id=l.delivery
                WHERE l.delivery=? AND o.delivered=0""", (delivery,)).fetchone()
            if (claim is None or claim["expires"] <= now
                    or (claim["owner"], claim["digest"], claim["players"]) != (target, digest, roster)):
                raise Denied("delivery lease unavailable")
            db.execute("INSERT INTO core_delivery_receipts VALUES (?,?,?,?)", (delivery, target, digest, roster))
            db.execute("UPDATE core_outbox SET delivered=1 WHERE id=?", (delivery,))
            db.execute("DELETE FROM core_delivery_leases WHERE delivery=?", (delivery,))
            return {"acknowledged": True}

    def delivery_audience(self, target, delivery, lease, recipients, *, contexts=None):
        """Revalidate just before dispatch; never infer permission from the old lease."""
        identifier(target)
        if (type(delivery) is not int or delivery < 1 or not isinstance(lease, str)
                or not 1 <= len(lease) <= 128 or not callable(recipients)):
            raise ValueError("invalid delivery validation")
        digest = hashlib.sha256(lease.encode()).hexdigest()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT l.*,b.channel,b.delivery_mode,e.message FROM core_delivery_leases l
                JOIN core_outbox o ON o.id=l.delivery JOIN core_bindings b ON b.id=o.binding
                JOIN core_events e ON e.cursor=o.event
                WHERE l.delivery=? AND o.delivered=0""", (delivery,)).fetchone()
            if (row is None or row["expires"] <= int(time.time())
                    or (row["owner"], row["digest"]) != (target, digest)):
                raise Denied("delivery lease unavailable")
            original = json.loads(row["players"])
            lease_contexts = json.loads(row["contexts"])
            if lease_contexts and contexts is None:
                raise Denied("current connection contexts required")
            current_contexts = connected_contexts(contexts, original)
            allowed = recipients(row["channel"], original)
            if not isinstance(allowed, list) or any(player not in original for player in allowed):
                raise ValueError("invalid authorized recipients")
            message = self._message(db, row["message"])
            if lease_contexts or contexts is not None:
                allowed = [p for p in allowed if current_contexts.get(p, "") == lease_contexts.get(p, "")]
            allowed = self._recipient_preferences(db, target, message["origin"], sorted(set(allowed)), lease_contexts)
            if row["delivery_mode"] == "live":
                frozen = db.execute("SELECT players FROM core_delivery_audiences WHERE delivery=?", (delivery,)).fetchone()
                if frozen:
                    audience = json.loads(frozen["players"])
                    allowed = [player for player in allowed if player in audience]
                db.execute("INSERT OR REPLACE INTO core_delivery_audiences(delivery,players,contexts) VALUES (?,?,?)",
                           (delivery, encoded(allowed), encoded({p: lease_contexts[p] for p in allowed if p in lease_contexts})))
                if not allowed:
                    self._settle_delivery(db, delivery, "no_recipients", int(time.time()))
                    # The complete original roster is safely skipped. A later
                    # receipt from this exact lease remains idempotent.
                    db.execute("INSERT OR IGNORE INTO core_delivery_receipts VALUES (?,?,?,?)",
                               (delivery, target, digest, row["players"]))
            return {"players": allowed}
