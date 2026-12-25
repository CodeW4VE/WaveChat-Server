"""Almacenamiento SQLite de mensajes privados de WaveChat."""
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path


def clean_uuid(value: str) -> str:
    value = str(value or "").replace("-", "").lower()
    if len(value) != 32 or any(c not in "0123456789abcdef" for c in value):
        raise ValueError("UUID invalido")
    return value


class DmStore:
    def __init__(self, path):
        self.path = str(Path(path))
        self._setup()

    @contextmanager
    def _connect(self):
        # `with sqlite3.connect(...)` commits but never closes: every DM poll
        # left the database open, and the banco hub ran out of files (1024)
        # in about ten minutes, 11261 "Too many open files" (21-dic). Same
        # shape as core_store._db: commit or roll back, then close.
        db = sqlite3.connect(self.path, timeout=10)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db
        finally:
            db.close()

    def _setup(self):
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS dm_profiles (
                    uuid TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    seen_ms INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS dm_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sender_uuid TEXT NOT NULL,
                    sender_name TEXT NOT NULL,
                    recipient_uuid TEXT NOT NULL,
                    recipient_name TEXT NOT NULL,
                    body TEXT NOT NULL,
                    created_ms INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS dm_inbox
                    ON dm_messages(recipient_uuid, id);
                CREATE INDEX IF NOT EXISTS dm_outbox
                    ON dm_messages(sender_uuid, id);
                CREATE TABLE IF NOT EXISTS dm_friendships (
                    requester_uuid TEXT NOT NULL,
                    addressee_uuid TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('pending', 'accepted')),
                    created_ms INTEGER NOT NULL,
                    updated_ms INTEGER NOT NULL,
                    PRIMARY KEY(requester_uuid, addressee_uuid),
                    CHECK(requester_uuid <> addressee_uuid)
                );
                CREATE INDEX IF NOT EXISTS dm_friends_addressee
                    ON dm_friendships(addressee_uuid, status);
                CREATE TABLE IF NOT EXISTS dm_presence (
                    uuid TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    server_name TEXT NOT NULL,
                    server_address TEXT NOT NULL,
                    updated_ms INTEGER NOT NULL
                );
            """)

    def touch_profile(self, uuid: str, name: str):
        uuid = clean_uuid(uuid)
        name = str(name or "").strip()[:16]
        if not name:
            raise ValueError("empty name")
        now = int(time.time() * 1000)
        with self._connect() as db:
            db.execute("""
                INSERT INTO dm_profiles(uuid, name, seen_ms) VALUES(?, ?, ?)
                ON CONFLICT(uuid) DO UPDATE SET name=excluded.name, seen_ms=excluded.seen_ms
            """, (uuid, name, now))

    def send(self, sender_uuid: str, sender_name: str, recipient_uuid: str,
             recipient_name: str, body: str):
        sender_uuid = clean_uuid(sender_uuid)
        recipient_uuid = clean_uuid(recipient_uuid)
        sender_name = str(sender_name or "").strip()[:16]
        recipient_name = str(recipient_name or "").strip()[:16] or "Player"
        body = " ".join(str(body or "").split())[:500]
        if sender_uuid == recipient_uuid:
            raise ValueError("you cannot message yourself")
        if not sender_name or not body:
            raise ValueError("empty message")
        now = int(time.time() * 1000)
        with self._connect() as db:
            # Guardar el nombre visto permite abrir la conversacion incluso si el
            # destinatario todavia no instalo WaveChat ni inicio sesion en el relay.
            db.execute("""
                INSERT INTO dm_profiles(uuid, name, seen_ms) VALUES(?, ?, ?)
                ON CONFLICT(uuid) DO UPDATE SET name=excluded.name, seen_ms=excluded.seen_ms
            """, (sender_uuid, sender_name, now))
            db.execute("""
                INSERT INTO dm_profiles(uuid, name, seen_ms) VALUES(?, ?, ?)
                ON CONFLICT(uuid) DO NOTHING
            """, (recipient_uuid, recipient_name, now))
            cur = db.execute("""
                INSERT INTO dm_messages(sender_uuid, sender_name, recipient_uuid,
                                        recipient_name, body, created_ms)
                VALUES(?, ?, ?, ?, ?, ?)
            """, (sender_uuid, sender_name, recipient_uuid, recipient_name, body, now))
            row = db.execute("SELECT * FROM dm_messages WHERE id=?", (cur.lastrowid,)).fetchone()
        return dict(row)

    def sync(self, uuid: str, after: int = 0, limit: int = 500):
        uuid = clean_uuid(uuid)
        after = max(0, int(after or 0))
        limit = max(1, min(500, int(limit)))
        with self._connect() as db:
            if after:
                rows = db.execute("""
                    SELECT * FROM dm_messages
                    WHERE id > ? AND (sender_uuid=? OR recipient_uuid=?)
                    ORDER BY id ASC LIMIT ?
                """, (after, uuid, uuid, limit)).fetchall()
            else:
                # Primera conexion: las ultimas 500, pero entregadas en orden.
                rows = db.execute("""
                    SELECT * FROM (
                        SELECT * FROM dm_messages
                        WHERE sender_uuid=? OR recipient_uuid=?
                        ORDER BY id DESC LIMIT ?
                    ) ORDER BY id ASC
                """, (uuid, uuid, limit)).fetchall()
        return [dict(row) for row in rows]

    def touch_presence(self, uuid: str, name: str, server_name: str,
                       server_address: str, now_ms=None):
        """Heartbeat. Solo se expone luego a amistades aceptadas."""
        uuid = clean_uuid(uuid)
        name = str(name or "").strip()[:16]
        server_name = " ".join(str(server_name or "").split())[:64]
        server_address = " ".join(str(server_address or "").split())[:128]
        if not name:
            raise ValueError("empty name")
        now = int(time.time() * 1000) if now_ms is None else int(now_ms)
        with self._connect() as db:
            db.execute("""
                INSERT INTO dm_presence(uuid, name, server_name, server_address, updated_ms)
                VALUES(?, ?, ?, ?, ?)
                ON CONFLICT(uuid) DO UPDATE SET
                    name=excluded.name,
                    server_name=excluded.server_name,
                    server_address=excluded.server_address,
                    updated_ms=excluded.updated_ms
            """, (uuid, name, server_name, server_address, now))
            # Una fila vieja no dice "offline" mejor que su ausencia y no hace
            # falta conservar para siempre por donde jugo alguien.
            db.execute("DELETE FROM dm_presence WHERE updated_ms < ?",
                       (now - 7 * 86400 * 1000,))

    def friend_request(self, requester_uuid: str, addressee_uuid: str,
                       addressee_name: str):
        requester_uuid = clean_uuid(requester_uuid)
        addressee_uuid = clean_uuid(addressee_uuid)
        if requester_uuid == addressee_uuid:
            raise ValueError("you cannot add yourself")
        name = str(addressee_name or "").strip()[:16] or "Player"
        now = int(time.time() * 1000)
        with self._connect() as db:
            db.execute("""
                INSERT INTO dm_profiles(uuid, name, seen_ms) VALUES(?, ?, ?)
                ON CONFLICT(uuid) DO NOTHING
            """, (addressee_uuid, name, now))
            row = db.execute("""
                SELECT * FROM dm_friendships
                WHERE (requester_uuid=? AND addressee_uuid=?)
                   OR (requester_uuid=? AND addressee_uuid=?)
            """, (requester_uuid, addressee_uuid,
                  addressee_uuid, requester_uuid)).fetchone()
            if row is not None:
                if row["status"] == "accepted":
                    return "accepted"
                # Dos solicitudes cruzadas equivalen a aceptar: ambos ya dijeron si.
                if row["requester_uuid"] == addressee_uuid:
                    db.execute("""
                        UPDATE dm_friendships SET status='accepted', updated_ms=?
                        WHERE requester_uuid=? AND addressee_uuid=?
                    """, (now, addressee_uuid, requester_uuid))
                    return "accepted"
                return "pending"
            db.execute("""
                INSERT INTO dm_friendships(requester_uuid, addressee_uuid,
                                           status, created_ms, updated_ms)
                VALUES(?, ?, 'pending', ?, ?)
            """, (requester_uuid, addressee_uuid, now, now))
        return "pending"

    def friend_accept(self, addressee_uuid: str, requester_uuid: str):
        addressee_uuid = clean_uuid(addressee_uuid)
        requester_uuid = clean_uuid(requester_uuid)
        now = int(time.time() * 1000)
        with self._connect() as db:
            changed = db.execute("""
                UPDATE dm_friendships SET status='accepted', updated_ms=?
                WHERE requester_uuid=? AND addressee_uuid=? AND status='pending'
            """, (now, requester_uuid, addressee_uuid)).rowcount
            if changed == 0:
                row = db.execute("""
                    SELECT status FROM dm_friendships
                    WHERE status='accepted' AND
                          ((requester_uuid=? AND addressee_uuid=?) OR
                           (requester_uuid=? AND addressee_uuid=?))
                """, (requester_uuid, addressee_uuid,
                      addressee_uuid, requester_uuid)).fetchone()
                if row is None:
                    raise ValueError("that friend request does not exist")

    def friend_remove(self, uuid: str, other_uuid: str):
        uuid = clean_uuid(uuid)
        other_uuid = clean_uuid(other_uuid)
        with self._connect() as db:
            db.execute("""
                DELETE FROM dm_friendships
                WHERE (requester_uuid=? AND addressee_uuid=?)
                   OR (requester_uuid=? AND addressee_uuid=?)
            """, (uuid, other_uuid, other_uuid, uuid))

    def social(self, uuid: str, now_ms=None, online_window_ms=45_000):
        uuid = clean_uuid(uuid)
        now = int(time.time() * 1000) if now_ms is None else int(now_ms)
        cutoff = now - int(online_window_ms)
        with self._connect() as db:
            accepted = db.execute("""
                SELECT
                    CASE WHEN f.requester_uuid=? THEN f.addressee_uuid
                         ELSE f.requester_uuid END AS uuid,
                    p.name AS name,
                    pr.server_name AS server_name,
                    pr.server_address AS server_address,
                    pr.updated_ms AS presence_ms
                FROM dm_friendships f
                JOIN dm_profiles p ON p.uuid =
                    CASE WHEN f.requester_uuid=? THEN f.addressee_uuid
                         ELSE f.requester_uuid END
                LEFT JOIN dm_presence pr ON pr.uuid = p.uuid
                WHERE f.status='accepted'
                  AND (f.requester_uuid=? OR f.addressee_uuid=?)
                ORDER BY lower(p.name)
            """, (uuid, uuid, uuid, uuid)).fetchall()
            incoming = db.execute("""
                SELECT p.uuid, p.name FROM dm_friendships f
                JOIN dm_profiles p ON p.uuid=f.requester_uuid
                WHERE f.addressee_uuid=? AND f.status='pending'
                ORDER BY f.created_ms ASC
            """, (uuid,)).fetchall()
            outgoing = db.execute("""
                SELECT p.uuid, p.name FROM dm_friendships f
                JOIN dm_profiles p ON p.uuid=f.addressee_uuid
                WHERE f.requester_uuid=? AND f.status='pending'
                ORDER BY f.created_ms ASC
            """, (uuid,)).fetchall()
        friends = []
        for row in accepted:
            seen = int(row["presence_ms"] or 0)
            online = seen >= cutoff
            friends.append({
                "uuid": row["uuid"],
                "name": row["name"],
                "online": online,
                "serverName": row["server_name"] if online else "",
                "serverAddress": row["server_address"] if online else "",
                "lastSeen": seen,
            })
        friends.sort(key=lambda f: (not f["online"], f["name"].lower()))
        return {
            "friends": friends,
            "incoming": [dict(row) for row in incoming],
            "outgoing": [dict(row) for row in outgoing],
        }
