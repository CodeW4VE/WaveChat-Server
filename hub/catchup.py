"""What was said while the bridge was away, and where it stopped reading.

The community store keeps every line, so nothing said in the game is lost when
the bridge (or the whole hub) is down: what was lost was the *place*, because
the feed started from the newest line every time. Now the bridge writes down
where it stopped, and a heartbeat that says it was alive.

The rules MineWave chose for its old bot on 8-dic-2026 (option C):

- **Up to 15 messages**: a short notice and then the messages themselves, as if
  they had just been said, each with its own face.
- **More than 15**: one summary instead of a flood.
- **Away more than 6 hours**: nothing. That conversation is over, and replaying
  it into a channel that moved on is worse than the gap.
- **First start ever** (no notes yet): nothing either, or the first start would
  replay the community's whole history.

Joins, leaves and server news from the gap are never replayed: "Alice joined"
six minutes late is wrong, not late.

Pure: the bridge reads and writes, this only decides.
"""
import json
import os
import time
from pathlib import Path

LIMIT = 15
MAX_GAP = 6 * 3600
# A heartbeat this often. A gap shorter than this cannot be measured and does
# not need to be: the cursor still says exactly where the feed stopped.
BEAT = 10


class State:
    """`feed_cursor`, `last_discord_id` and `beat`, in a small JSON file."""

    def __init__(self, path):
        self.path = Path(path)
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        self.feed_cursor = data.get("feed_cursor") if isinstance(data.get("feed_cursor"), int) else None
        self.last_discord_id = (data.get("last_discord_id")
                                if isinstance(data.get("last_discord_id"), int) else None)
        beat = data.get("beat")
        self.beat = float(beat) if isinstance(beat, (int, float)) else None
        # What the file said at start: the gap is measured against this, never
        # against a beat this process has written since.
        self.previous_beat = self.beat
        self.previous_discord_id = self.last_discord_id

    def save(self, now=None):
        self.beat = time.time() if now is None else now
        data = {"feed_cursor": self.feed_cursor, "last_discord_id": self.last_discord_id,
                "beat": self.beat}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps(data), encoding="utf-8")
            os.replace(temporary, self.path)
        except OSError as error:
            print("[wavechat] could not keep the bridge's place: %s" % error)


def away_for(state, now=None):
    """Seconds since the bridge was last alive, or None when it never was."""
    if state.previous_beat is None:
        return None
    return max(0.0, (time.time() if now is None else now) - state.previous_beat)


def missed(state, now=None, max_gap=MAX_GAP):
    """Whether what came in meanwhile is worth catching up on at all."""
    gap = away_for(state, now)
    return gap is not None and gap <= max_gap


def plan(pending, limit=LIMIT):
    """'none', 'replay' (send them as usual) or 'summary', for the missed messages."""
    if not pending:
        return "none"
    return "replay" if len(pending) <= limit else "summary"


def summary_lines(rows, labels=None, budget=3800):
    """`<t:...:t> **Alice** [smp]: hi`, newest last, as many as fit; and how many did not.

    rows: core messages (name, body, origin, created_ms). Discord renders the
    `<t:...:t>` in each reader's own time zone.
    """
    labels = labels or {}
    lines = []
    for row in rows:
        label = labels.get(row.get("origin"), "")
        body = " ".join((row.get("body") or "").split())
        if len(body) > 200:
            body = body[:199].rstrip() + "…"
        lines.append("<t:%d:t> **%s**%s: %s" % (int(row.get("created_ms", 0)) // 1000, row.get("name", "?"),
                                                 (" [%s]" % label) if label else "", body))
    kept, used = [], 0
    for line in reversed(lines):
        if used + len(line) + 1 > budget:
            break
        kept.append(line)
        used += len(line) + 1
    kept.reverse()
    return kept, len(lines) - len(kept)
