"""Forget chat older than `chat_keep_days`, with everything that hangs off it.

Run once a day by the `wavechat-chat-retention` timer of the piece. Without
it the chat database only ever grew: every line, edit, reaction and retry key
since the first day, on whatever small VPS the hub happens to live (review of
20-dic-2026). Private messages are not here: those keep the last 500 per
conversation on their own.

What goes with an old message, in one transaction:

- its reactions and its provenance;
- its events, and the deliveries queued for them (leases, receipts and the
  rest cascade);
- the retry keys (nonces) whose saved answer is that message, because that
  answer holds the text being forgotten;
- the quote in any newer reply that pointed at it: the reply stays, without
  a quote of something that no longer exists.

Cursors never go backwards (AUTOINCREMENT), so a client that was reading
simply finds fewer events; one with a cursor past the end is reset, which the
store already does for any stale cursor.
"""
import sqlite3
import sys
import time

from . import config

DAY_MS = 24 * 3600 * 1000


def prune(path, keep_days, now_ms=None):
    """Delete messages older than `keep_days`. Returns how many went.

    `keep_days` 0 or less means keep everything, on purpose: a community that
    wants its whole history says so with one number."""
    if keep_days is None or int(keep_days) <= 0:
        return 0
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    cutoff = now_ms - int(keep_days) * DAY_MS
    db = sqlite3.connect(str(path), timeout=30)
    try:
        db.execute("PRAGMA foreign_keys=ON")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "core_messages" not in tables:
            return 0
        with db:
            db.execute("CREATE TEMP TABLE IF NOT EXISTS gone (id TEXT PRIMARY KEY)")
            db.execute("DELETE FROM gone")
            db.execute("INSERT INTO gone SELECT id FROM core_messages WHERE created_ms < ?", (cutoff,))
            count = db.execute("SELECT COUNT(*) FROM gone").fetchone()[0]
            if not count:
                return 0
            db.execute("UPDATE core_messages SET reply_to=NULL WHERE reply_to IN (SELECT id FROM gone)"
                       " AND id NOT IN (SELECT id FROM gone)")
            db.execute("DELETE FROM core_outbox WHERE event IN (SELECT cursor FROM core_events"
                       " WHERE message IN (SELECT id FROM gone))")
            db.execute("DELETE FROM core_events WHERE message IN (SELECT id FROM gone)")
            db.execute("DELETE FROM core_reactions WHERE message IN (SELECT id FROM gone)")
            db.execute("DELETE FROM core_provenance WHERE message IN (SELECT id FROM gone)")
            db.execute("DELETE FROM core_nonces WHERE json_extract(response, '$.id') IN (SELECT id FROM gone)")
            db.execute("UPDATE core_messages SET reply_to=NULL WHERE id IN (SELECT id FROM gone)")
            db.execute("DELETE FROM core_messages WHERE id IN (SELECT id FROM gone)")
            db.execute("DELETE FROM gone")
        return count
    finally:
        db.close()


def main():
    keep = config.CHAT_KEEP_DAYS
    if not config.CHAT_DB.exists():
        return 0
    try:
        gone = prune(config.CHAT_DB, keep)
    except sqlite3.Error as error:
        print("[retention] could not prune the chat: %s" % error, file=sys.stderr)
        return 1
    if gone:
        print("[retention] forgot %d chat message%s older than %d days"
              % (gone, "" if gone == 1 else "s", keep))
    return 0


if __name__ == "__main__":
    sys.exit(main())
