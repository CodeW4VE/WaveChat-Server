#!/usr/bin/env python3
"""The four things the hub still lacked to replace MineWave's old bridge (11-dic-2026).

1. Catch-up: what was said while the bridge was away (both ways).
2. Emojis published again when the community changes them.
3. Stickers, spoilers, polls, voice notes, forwards and files, readable in the game.
4. Replies from the game: a small clickable line, as the old bot did.

Nothing here logs into Discord: Discord's objects are stand-ins with the same
attribute names discord.py gives them.

    tools/test_discord_extras.py
"""
import asyncio
import datetime
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("W4VE_DATA_DIR", tempfile.mkdtemp(prefix="extras-data-"))

from hub import bridge, catchup, discord_extras as extras  # noqa: E402

failures = 0


def check(what, ok, detail=""):
    global failures
    print(("  ok    " if ok else "  FALLA ") + what + (("  -> " + repr(detail)) if detail and not ok else ""))
    if not ok:
        failures += 1


class Attachment(SimpleNamespace):
    def is_spoiler(self):
        return self.filename.startswith("SPOILER_")

    def is_voice_message(self):
        return getattr(self, "voice", False)


def attachment(filename, content_type="image/png", size=2048, **more):
    return Attachment(filename=filename, content_type=content_type, size=size, url="https://cdn/" + filename, **more)


def message(content="", **more):
    base = dict(content=content, attachments=[], stickers=[], poll=None, message_snapshots=[],
                type=SimpleNamespace(name="default"), author=SimpleNamespace(display_name="Bob", bot=False),
                id=1, webhook_id=None)
    base.update(more)
    return SimpleNamespace(**base)


# ------------------------------------------------------------------ 3. extras
print("-- what is not text --")
png = SimpleNamespace(name="Peepo Hug", format=SimpleNamespace(name="png"), url="https://media/s1.png", id=1)
lottie = SimpleNamespace(name="Wumpus", format=SimpleNamespace(name="lottie"), url=None, id=2)
m = message(stickers=[png, lottie])
check("a sticker that is a picture is fetched", extras.sticker_urls(m) == ["https://media/s1.png"], extras.sticker_urls(m))
check("both are labelled, the Lottie only labelled",
      extras.notes(m) == ["[sticker] Peepo Hug", "[sticker] Wumpus"], extras.notes(m))
check("a sticker with no url gets Discord's address",
      extras.sticker_url(SimpleNamespace(format=SimpleNamespace(name="gif"), url=None, id=77))
      == "https://media.discordapp.net/stickers/77.gif")

secret = attachment("SPOILER_ending.png")
plain = attachment("cat.png")
m = message(attachments=[secret, plain])
check("a spoiler is never published as a picture", extras.pictures(m) == [plain])
check("it says there was one, without showing it", extras.notes(m) == ["[spoiler] SPOILER_ending.png"], extras.notes(m))

voice = attachment("voice-message.ogg", "audio/ogg", voice=True, duration=7.4)
m = message(attachments=[voice])
check("a voice note reads [voice] 0:07", extras.compose("", m) == "[voice] 0:07", extras.compose("", m))
check("and is not also a [file]", extras.file_notes(m) == [])

poll = SimpleNamespace(question="Nether hub tonight?",
                       answers=[SimpleNamespace(text=t) for t in ["yes", "no", "maybe", "a", "b", "c", "d"]])
note = extras.poll_note(message(poll=poll))
check("a poll reads question and answers", note == "[poll] Nether hub tonight? · yes / no / maybe / a / b / +2", note)

inside = SimpleNamespace(content="look at\nthis", attachments=[attachment("base.png")], stickers=[])
m = message(message_snapshots=[inside])
check("a forward says what it carried", extras.forwarded(m) == "[forwarded] look at this")
check("and its picture travels too", [a.filename for a in extras.pictures(m)] == ["base.png"])

jar = attachment("[img:x.png:9x9].jar", "application/java-archive", size=2411724)
m = message(attachments=[jar, plain])
check("a file that is not a picture is announced, brackets made harmless",
      extras.file_notes(m, published=[plain]) == ["[file] (img:x.png:9x9).jar (2.3 MB)"], extras.file_notes(m, [plain]))
check("a picture its sender may not post is announced as a file",
      extras.file_notes(message(attachments=[plain])) == ["[file] cat.png (2.0 KB)"])
check("a video reads [video]", extras.file_notes(message(attachments=[attachment("clip.mp4", "video/mp4", 10)]))
      == ["[video] clip.mp4 (10 B)"])

pin = message(type=SimpleNamespace(name="pins_add"), system_content="Hugo pinned a message to this channel.")
check("a system message carries its own text", extras.compose("", pin) == "[pinned] Hugo pinned a message to this channel.")

now = 1_755_800_000
check("a relative timestamp reads like Discord", extras.timestamps("<t:%d:R>" % (now + 7199), now) == "in 2 h")
check("a date one reads as a date", extras.timestamps("<t:%d:d>" % now, now) == "21/08/2025")
check("a time one says UTC", extras.timestamps("<t:%d:t>" % now, now).endswith("UTC"))

m = message(stickers=[png], attachments=[jar], message_snapshots=[SimpleNamespace(content="old", attachments=[], stickers=[])])
line = extras.compose("hey", m, ["[img:abc.png:64x64]"])
check("all of it in reading order",
      line == "[forwarded] old hey [img:abc.png:64x64] [sticker] Peepo Hug [file] (img:x.png:9x9).jar (2.3 MB)", line)
check("nothing at all is nothing", extras.compose("", message()) == "")
said = extras.compose("the end: ||Bruce dies|| and ||he\nwas a ghost|| ok", message())
check("a text spoiler is hidden like a spoiler picture", said == "the end: [spoiler] and [spoiler] ok", said)
check("a lonely || is left alone", extras.compose("a || b", message()) == "a || b")

# ------------------------------------------------------------------ 4. replies
print("-- replies from the game --")
head = extras.reply_header("carl_dc", "me", "https://discord.com/channels/1/2/3")
check("a clickable small line", head == "-# ↪ [carl\\_dc](https://discord.com/channels/1/2/3) · me", head)
head = extras.reply_header("A_[raro]", "use *this* | ok", None)
check("markdown in a name or quote is shown, not obeyed",
      head == "-# ↪ **A\\_\\[raro\\]** · use \\*this\\* \\| ok", head)
head = extras.reply_header("x", "@Hugo look")
check("a quoted @name does not ping again", "@​Hugo" in head, head)
from hub import discord_text  # noqa: E402
check("not even after the mention rules run",
      "<@" not in discord_text.to_discord(head, aliases={"hugo": "123"}))
check("a long quote is cut", len(extras.reply_header("x", "a" * 400)) < 160)

# ------------------------------------------------------------------ 1. catch-up
print("-- where the bridge stopped --")
folder = Path(tempfile.mkdtemp(prefix="catchup-"))
state = catchup.State(folder / "place.json")
check("first start: never alive, nothing to catch up", catchup.away_for(state) is None and not catchup.missed(state))
state.feed_cursor, state.last_discord_id = 41, 9000
state.save(now=1000.0)
again = catchup.State(folder / "place.json")
check("the place survives a restart", (again.feed_cursor, again.last_discord_id, again.previous_beat) == (41, 9000, 1000.0))
check("away an hour: catch up", catchup.missed(again, now=1000 + 3600))
check("away seven hours: that conversation is over", not catchup.missed(again, now=1000 + 7 * 3600))
(folder / "broken.json").write_text("{not json")
check("a broken file is a first start, not a crash", catchup.State(folder / "broken.json").feed_cursor is None)
check("15 replay, 16 summarise", catchup.plan([1] * 15) == "replay" and catchup.plan([1] * 16) == "summary"
      and catchup.plan([]) == "none")
rows = [{"name": "P%d" % i, "body": "line %d" % i, "origin": "o1", "created_ms": 1_700_000_000_000 + i}
        for i in range(200)]
lines, earlier = catchup.summary_lines(rows, {"o1": "smp"}, budget=500)
check("a summary keeps the newest that fit", lines[-1].endswith("**P199** [smp]: line 199") and earlier > 0
      and earlier + len(lines) == 200, (lines[-1], earlier))
check("and fits", sum(len(x) + 1 for x in lines) <= 500)


class Store:
    def __init__(self, events):
        self.events = events  # [(cursor, kind, row)]

    def last_event(self):
        return self.events[-1][0] if self.events else 0

    def events_after(self, cursor, limit=100):
        return [e for e in self.events if e[0] > cursor][:limit]


def row(i, subject="minecraft:abc", origin="o1", body=None):
    return {"id": "m%d" % i, "subject": subject, "name": "Alice", "origin": origin, "body": body or "msg %d" % i,
            "channel": "general", "deleted": False, "created_ms": 1_700_000_000_000 + i, "reply_to": None}


def a_bridge(events, saved=None, away=60):
    hub = bridge.Bridge.__new__(bridge.Bridge)
    hub.last_error = ""
    hub.native = SimpleNamespace(store=Store(events), publish_channel="general", servers={"o1": "smp"})
    path = Path(tempfile.mkdtemp(prefix="place-")) / "p.json"
    if saved is not None:
        path.write_text(json.dumps({"feed_cursor": saved, "last_discord_id": 5, "beat": time.time() - away}))
    hub.place = catchup.State(path)
    hub.notices = []

    async def notice(text, summary=None):
        hub.notices.append((text, summary))
    hub._notice = notice
    return hub


async def start(hub):
    return await hub._feed_start(hub.native.store)

events = [(i, "created", row(i)) for i in range(1, 11)]
hub = a_bridge(events)
check("first start begins at the newest line, says nothing",
      asyncio.run(start(hub)) == (10, 10) and hub.notices == [])

events = [(i, "created", row(i)) for i in range(1, 11)] + [(11, "created", row(11, subject="server:x", body="Bob joined"))]
hub = a_bridge(events, saved=7)
check("three missed: replay from where it stopped", asyncio.run(start(hub)) == (7, 11), hub.notices)
check("with a notice that does not count the join", hub.notices and "3 messages" in hub.notices[0][0], hub.notices)

events += [(i, "created", row(i, origin="discord")) for i in range(12, 40)]
hub = a_bridge(events, saved=7)
check("Discord's own lines are not missed messages", asyncio.run(start(hub)) == (7, 39) and "3 messages" in hub.notices[0][0])

events = [(i, "created", row(i)) for i in range(1, 41)]
hub = a_bridge(events, saved=10)
check("thirty missed: one summary, then on from the newest", asyncio.run(start(hub)) == (40, 40))
check("the summary lists them", hub.notices and "30 messages" in hub.notices[0][0]
      and "line" not in hub.notices[0][0] and "msg 40" in (hub.notices[0][1] or ""), hub.notices)
check("and the place moves past them", hub.place.feed_cursor == 40)

hub = a_bridge(events, saved=10, away=7 * 3600)
check("away too long: nothing, from the newest", asyncio.run(start(hub)) == (40, 40) and hub.notices == [])

# The feed itself, with a missed join that must not be replayed.
events = [(1, "created", row(1)), (2, "created", row(2, subject="server:x", body="Bob joined the game")),
          (3, "created", row(3))]
hub = a_bridge(events, saved=0)
hub._mirrored, hub._mirrored_back, hub._discord_for_hub, hub._bot_reactions = {}, {}, {}, {}
sent, system = [], []


async def to_discord(who, text, quiet=False, face=None):
    sent.append(text)
    return None


async def system_to_discord(label, body):
    system.append(body)
hub._to_discord, hub._system_to_discord = to_discord, system_to_discord


async def run_feed():
    task = asyncio.create_task(hub._feed())
    await asyncio.sleep(0.4)
    hub.native.store.events.append((4, "created", row(4, subject="server:x", body="Carl joined the game")))
    await asyncio.sleep(1.4)
    task.cancel()
asyncio.run(run_feed())
check("the missed lines reach Discord", sent == ["msg 1", "msg 3"], sent)
check("the missed join does not, the new one does", system == ["Carl joined the game"], system)
check("and the place is written down", hub.place.feed_cursor == 4)

print("-- what Discord said meanwhile --")


class Channel:
    def __init__(self, messages):
        self.messages = messages
        self.asked = None

    def history(self, after=None, limit=None, oldest_first=None):
        self.asked = (after.id, limit, oldest_first)
        found = [m for m in self.messages if m.id > after.id]

        async def generate():
            for m in found:
                yield m
        return generate()


def discord_message(i, content="hi", bot=False, hours=0.0, webhook=None):
    return message(content, id=i, author=SimpleNamespace(display_name="P%d" % i, bot=bot), webhook_id=webhook,
                   created_at=datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours))


def discord_bridge(messages, saved=5, away=60):
    hub = a_bridge([], saved=0, away=away)
    hub.place.last_discord_id = saved
    hub.place.previous_discord_id = saved
    channel = Channel(messages)
    hub.client = SimpleNamespace(get_channel=lambda _id: channel)
    hub._from_discord = {}
    hub.passed, hub.said = [], []

    async def to_game(m):
        hub.passed.append(m.id)
    hub._to_game = to_game
    hub.native = SimpleNamespace(from_discord=lambda who, name, text, reply_to=None: hub.said.append((name, text)))
    return hub, channel

bridge.config.DISCORD_CHANNEL = "20"
msgs = [discord_message(4), discord_message(6), discord_message(7, bot=True), discord_message(8, webhook=1),
        discord_message(9, "!!pb make"), discord_message(10, hours=8), discord_message(11)]
hub, channel = discord_bridge(msgs)
asyncio.run(hub._discord_catchup(True))
check("people's messages since the last one read reach the game", hub.passed == [6, 11], hub.passed)
check("asked oldest first, after the last one read", channel.asked == (5, 200, True), channel.asked)
check("and the place moves to the newest seen", hub.place.last_discord_id == 11)

hub, _ = discord_bridge([discord_message(i) for i in range(6, 30)])
asyncio.run(hub._discord_catchup(True))
check("more than 15: one line in the game instead", hub.passed == [] and len(hub.said) == 1
      and "24 messages" in hub.said[0][1], hub.said)

hub, _ = discord_bridge([discord_message(6)], away=7 * 3600)
asyncio.run(hub._discord_catchup(True))
check("away too long at start: nothing", hub.passed == [])
hub, _ = discord_bridge([discord_message(6)], saved=None)
asyncio.run(hub._discord_catchup(True))
check("never read anything: nothing", hub.passed == [])

print("-- a whole Discord message into the game --")
hub = bridge.Bridge.__new__(bridge.Bridge)
hub.last_error, hub.native, hub.links = "", None, None
from collections import OrderedDict  # noqa: E402
hub._passed = OrderedDict()
said = []
hub.guardian = SimpleNamespace(say=lambda who, body: said.append((who, body)) or True)
hub.sent_in = 0


async def readable(m, text):
    return text
hub._readable = readable


async def store(a):
    return "[img:%s:1x1]" % a.filename


async def store_url(url):
    return "[img:sticker.png:1x1]"
hub._store, hub._store_url = store, store_url
from hub import discord_directory  # noqa: E402
discord_directory.can_send_media = lambda channel, author: True
m = message("look", id=50, attachments=[plain, secret, jar], stickers=[png], channel=None)
asyncio.run(hub._to_game(m))
check("text, pictures, sticker, labels and files in one line",
      said == [("Bob", "look [img:cat.png:1x1] [img:sticker.png:1x1] [sticker] Peepo Hug "
                       "[spoiler] SPOILER_ending.png [file] (img:x.png:9x9).jar (2.3 MB)")], said)
asyncio.run(hub._to_game(m))
check("the same Discord message never goes twice", len(said) == 1)
discord_directory.can_send_media = lambda channel, author: False
said.clear()
asyncio.run(hub._to_game(message("", id=51, attachments=[plain], stickers=[png], channel=None)))
check("without the right to post pictures: labels, nothing drawn",
      said == [("Bob", "[sticker] Peepo Hug [file] cat.png (2.0 KB)")], said)

print("-- spoilers on a community: covered like in Discord (21-dic) --")
check("spoiler_pictures takes only spoiler images",
      extras.spoiler_pictures(message(attachments=[plain, secret, jar])) == [secret])
said_covered = extras.compose("the end: ||Bruce dies|| ok", message(), covered=True)
check("covered: the text keeps its bars for the mod", said_covered == "the end: ||Bruce dies|| ok", said_covered)
fwd = message(message_snapshots=[SimpleNamespace(content="psst ||it was him||", attachments=[], stickers=[])])
check("old path: a forward hides its spoiler too",
      extras.compose("", fwd) == "[forwarded] psst [spoiler]", extras.compose("", fwd))
check("covered: a forward keeps it", extras.compose("", fwd, covered=True) == "[forwarded] psst ||it was him||")
check("a spoiler sent as a covered picture needs no label",
      extras.notes(message(attachments=[secret]), [secret]) == [])
check("one that did not go still says so", extras.notes(message(attachments=[secret]), []) == ["[spoiler] SPOILER_ending.png"])

sent_native = []
hub.native = SimpleNamespace(from_discord=lambda who, name, body, reply_to=None: sent_native.append(body) or {"id": "h1"})
hub._from_discord, hub._discord_for_hub = OrderedDict(), {}
discord_directory.can_send_media = lambda channel, author: True
import hub.discord_avatars as _avatars  # noqa: E402
_avatars.remember = lambda *a: None
_avatars.url_of_user = lambda author: ""
m = message("look ||the twist||", id=160, attachments=[plain, secret], stickers=[], channel=None,
            author=SimpleNamespace(display_name="Bob", bot=False, id=9), reference=None)
asyncio.run(hub._to_game(m))
check("community: picture, covered picture, text with bars, no label",
      sent_native == ["look ||the twist|| [img:cat.png:1x1] [spoil:SPOILER_ending.png:1x1]"], sent_native)
hub.native = None
said.clear()
asyncio.run(hub._to_game(message("look ||the twist||", id=161, attachments=[plain, secret], stickers=[], channel=None)))
check("old path: the same message never shows the spoiler",
      said == [("Bob", "look [spoiler] [img:cat.png:1x1] [spoiler] SPOILER_ending.png")], said)

print("-- a video from Discord: its first seconds, and the link a click opens --")
clip = attachment("clip.mov", "video/quicktime", size=17600000)
clip.url = "https://cdn.discordapp.com/attachments/1/2/clip.mov"
hidden = attachment("SPOILER_clip.mp4", "video/mp4")
check("a spoiler video is not previewed", extras.videos(message(attachments=[clip, hidden])) == [clip])


async def store_video(a):
    return a.url + " [img:abc-v25.gif:480x270]"
hub._store_video = store_video
discord_directory.can_send_media = lambda channel, author: True
said.clear()
asyncio.run(hub._to_game(message("watch", id=60, attachments=[clip], channel=None)))
check("the link goes right before the preview, no [video] label",
      said == [("Bob", "watch https://cdn.discordapp.com/attachments/1/2/clip.mov [img:abc-v25.gif:480x270]")], said)


async def no_preview(a):
    return None
hub._store_video = no_preview
said.clear()
asyncio.run(hub._to_game(message("", id=61, attachments=[clip], channel=None)))
check("without a preview it still says there was a video",
      said == [("Bob", "[video] clip.mov (16.8 MB)")], said)

# ------------------------------------------------------------------ 2. emojis
print("-- emojis published again when they change --")
from hub import emotes  # noqa: E402
calls = []
emotes.sync = lambda guild=None, **_: calls.append(guild) or 0
hub = bridge.Bridge.__new__(bridge.Bridge)
hub.last_error, hub._emote_sync = "", None
hub._guild = lambda: (None, SimpleNamespace(id=77))


async def burst():
    for _ in range(10):
        hub._sync_emotes(delay=0.2)
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.6)
asyncio.run(burst())
check("ten changes in a row publish once", calls == ["77"], calls)
emotes.sync = lambda guild=None, **_: 1
asyncio.run(burst())
check("a failure is said, not swallowed", "emojis" in hub.last_error, hub.last_error)

print()
print("OK" if not failures else "%d FALLAN" % failures)
sys.exit(1 if failures else 0)
