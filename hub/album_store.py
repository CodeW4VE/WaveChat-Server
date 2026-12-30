"""The server album: screenshots players add from the game, kept until somebody deletes them.

Not the chat's pictures on purpose: those live in media/ and are purged after a
week. These have their own folder, a JPEG thumbnail each (so the gallery does
not fetch 4 MB per card) and a row in SQLite with who added it and when.

Whoever added a picture can delete it; the server's operators can delete any.
"""
import contextlib
import io
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path

THUMB_SIDE = 480
THUMB_QUALITY = 85
PAGE = 60


class AlbumStore:
    def __init__(self, db_path: str, album_dir: str):
        self.dir = Path(album_dir)
        self.db_path = db_path
        self._lock = threading.Lock()
        with self._db() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS album ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " file TEXT NOT NULL,"
                " thumb TEXT NOT NULL,"
                " width INTEGER NOT NULL,"
                " height INTEGER NOT NULL,"
                " uploader_uuid TEXT NOT NULL,"
                " uploader_name TEXT NOT NULL,"
                " caption TEXT NOT NULL DEFAULT '',"
                " created_ms INTEGER NOT NULL,"
                " deleted INTEGER NOT NULL DEFAULT 0)")
            db.execute("CREATE INDEX IF NOT EXISTS album_live ON album(deleted, id)")

    @contextlib.contextmanager
    def _db(self):
        """One connection per operation: commit on success, always closed."""
        db = sqlite3.connect(self.db_path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _plain(uuid: str) -> str:
        return (uuid or "").replace("-", "").lower()

    def add(self, stored_name: str, blob: bytes, width: int, height: int,
            uploader_uuid: str, uploader_name: str, caption: str = ""):
        """Keep an already normalized picture. The same picture added again, by
        anybody, answers with the one that is there (its name is its hash)."""
        uuid = self._plain(uploader_uuid)
        with self._lock, self._db() as db:
            row = db.execute("SELECT * FROM album WHERE file = ? AND deleted = 0",
                             (stored_name,)).fetchone()
            if row is not None:
                return dict(row), False
            self.dir.mkdir(parents=True, exist_ok=True)
            dest = self.dir / stored_name
            if not dest.exists():
                tmp = dest.with_name(dest.name + "." + secrets.token_hex(6) + ".tmp")
                tmp.write_bytes(blob)
                os.replace(tmp, dest)
            thumb = self._thumbnail(dest)
            cur = db.execute(
                "INSERT INTO album(file, thumb, width, height, uploader_uuid, uploader_name,"
                " caption, created_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (stored_name, thumb, int(width), int(height), uuid, uploader_name,
                 caption or "", int(time.time() * 1000)))
            row = db.execute("SELECT * FROM album WHERE id = ?", (cur.lastrowid,)).fetchone()
            return dict(row), True

    def _thumbnail(self, image_path: Path) -> str:
        """A 480 px JPEG of the first frame: same hash + .t.jpg."""
        from PIL import Image
        name = image_path.name.rsplit(".", 1)[0] + ".t.jpg"
        dest = self.dir / name
        if dest.exists():
            return name
        with Image.open(image_path) as img:
            img.seek(0)
            im = img.convert("RGB")
            im.thumbnail((THUMB_SIDE, THUMB_SIDE), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            im.save(out, format="JPEG", quality=THUMB_QUALITY, optimize=True)
        tmp = dest.with_name(dest.name + "." + secrets.token_hex(6) + ".tmp")
        tmp.write_bytes(out.getvalue())
        os.replace(tmp, dest)
        return name

    def page(self, viewer_uuid: str, before: int = 0, admins=()):
        """Newest first, PAGE at a time. before = id of the last one the player has."""
        viewer = self._plain(viewer_uuid)
        admin_set = {self._plain(a) for a in admins}
        with self._db() as db:
            if before and before > 0:
                rows = db.execute("SELECT * FROM album WHERE deleted = 0 AND id < ?"
                                  " ORDER BY id DESC LIMIT ?", (before, PAGE + 1)).fetchall()
            else:
                rows = db.execute("SELECT * FROM album WHERE deleted = 0"
                                  " ORDER BY id DESC LIMIT ?", (PAGE + 1,)).fetchall()
        more = len(rows) > PAGE
        photos = [self.payload(r, viewer, viewer in admin_set) for r in rows[:PAGE]]
        return photos, more

    @staticmethod
    def payload(row, viewer: str = "", admin: bool = False):
        row = dict(row)
        return {
            "id": int(row["id"]),
            "file": row["file"],
            "thumb": row["thumb"],
            "width": int(row["width"]),
            "height": int(row["height"]),
            "by": row["uploader_name"],
            "byUuid": row["uploader_uuid"],
            "caption": row["caption"],
            "created": int(row["created_ms"]),
            "canDelete": bool(viewer) and (row["uploader_uuid"] == viewer or admin),
        }

    def delete(self, photo_id: int, requester_uuid: str, admins=()):
        """Answers "deleted", "missing" or "forbidden"."""
        requester = self._plain(requester_uuid)
        admin = requester in {self._plain(a) for a in admins}
        with self._lock, self._db() as db:
            row = db.execute("SELECT * FROM album WHERE id = ? AND deleted = 0",
                             (int(photo_id),)).fetchone()
            if row is None:
                return "missing"
            if row["uploader_uuid"] != requester and not admin:
                return "forbidden"
            db.execute("UPDATE album SET deleted = 1 WHERE id = ?", (int(photo_id),))
            still_used = db.execute("SELECT 1 FROM album WHERE file = ? AND deleted = 0",
                                    (row["file"],)).fetchone()
        if still_used is None:
            for name in (row["file"], row["thumb"]):
                try:
                    (self.dir / name).unlink()
                except FileNotFoundError:
                    pass
        return "deleted"
