"""Everything in a Discord message that is not its text, as a chat line can say it.

A Discord message can have no letters at all and still say something: a
sticker, a poll, a voice note, a forward, a file, a spoiler. A bridge that only
reads `content` sends all of those to the game as a blank line, or not at all.
MineWave's old bot learned each of these one complaint at a time; these are
its rules, kept pure so they can be tested without Discord:

- **Stickers** are drawn when they are a picture and always labelled
  `[sticker] Name`, because in Discord a sticker is not a loose image. A
  Lottie sticker is JSON, not a picture: it keeps only the label.
- **Spoilers** stay covered, like in Discord. On a community (native
  delivery) a spoiler picture travels as `[spoil:...]` and the text keeps its
  `||bars||`: the mod draws both covered until clicked, and the server hands
  players without the mod a plain `[spoiler]`. On the old single-server path
  (tellraw to everyone) nothing can be covered, so the picture is not
  published and the text reads `[spoiler]`. Showing it is the bug.
- **Voice notes** read `[voice] 0:07`.
- **Polls** read `[poll] question · yes / no`.
- **Forwards** arrive as an empty message with the original inside
  (`message_snapshots`); they read `[forwarded] what it said`.
- **Files** that do not travel as a picture read `[file] mod.jar (2.3 MB)`.
- **System messages** (pins, boosts, threads) carry their text in
  `system_content`, not `content`.
- **Timestamps** `<t:1755800000:R>` become something a player can read.

Square brackets in a name are neutralised: a file called `[img:x.png:9x9].jar`
must not become a picture token in the mod.
"""
import re
import time

MAX_NOTES = 6
MAX_POLL_ANSWERS = 5

TIMESTAMP = re.compile(r"<t:(-?\d{1,15})(?::([tTdDfFR]))?>")

SYSTEM_TAGS = {
    "pins_add": "pinned",
    "new_member": "joined",
    "premium_guild_subscription": "boost",
    "premium_guild_tier_1": "boost",
    "premium_guild_tier_2": "boost",
    "premium_guild_tier_3": "boost",
    "thread_created": "thread",
    "channel_name_change": "channel",
    "channel_follow_add": "channel",
    "poll_result": "poll",
}


def one_line(text):
    """Line breaks and odd spaces flattened, and no Minecraft colour codes."""
    return " ".join((text or "").replace("§", "").split())


def clean_name(text):
    """One line, no square brackets (they would read as a token), at most 64 characters."""
    text = one_line(text).replace("[", "(").replace("]", ")")
    return text[:61] + "..." if len(text) > 64 else text


def containers(message):
    """The message and, when it is a forward, what it carries inside."""
    return [message] + list(getattr(message, "message_snapshots", None) or [])


def is_spoiler(attachment):
    try:
        return bool(attachment.is_spoiler())
    except Exception:  # noqa: BLE001 - an object without the method
        return (getattr(attachment, "filename", "") or "").startswith("SPOILER_")


def voice_seconds(attachment):
    """Length of a voice note, or None when it is not one."""
    try:
        if not attachment.is_voice_message():
            return None
    except Exception:  # noqa: BLE001
        return None
    return getattr(attachment, "duration", None) or 0


def is_image(attachment):
    return (getattr(attachment, "content_type", "") or "").lower().startswith("image/")


def is_video(attachment):
    return (getattr(attachment, "content_type", "") or "").lower().startswith("video/")


def clock(seconds):
    """7 -> '0:07'."""
    try:
        total = int(round(float(seconds or 0)))
    except (TypeError, ValueError):
        total = 0
    return "%d:%02d" % (total // 60, total % 60)


def human_size(size):
    """1234567 -> '1.2 MB'."""
    try:
        size = int(size or 0)
    except (TypeError, ValueError):
        return "?"
    if size < 1024:
        return "%d B" % size
    for unit in ("KB", "MB", "GB"):
        size /= 1024.0
        if size < 1024 or unit == "GB":
            return "%.1f %s" % (size, unit)
    return "?"


def pictures(message):
    """Attachments that may travel as a picture: images, not spoilers, not voice notes.
    Forwards included: for whoever reads the game chat it is the same picture."""
    found = []
    for container in containers(message):
        for attachment in getattr(container, "attachments", None) or []:
            if is_spoiler(attachment) or voice_seconds(attachment) is not None:
                continue
            if is_image(attachment):
                found.append(attachment)
    return found


def spoiler_pictures(message):
    """Spoiler images, for a community: they travel covered (`[spoil:...]`).

    Only where the server hides them from players without the mod (native
    delivery); the old tellraw path never calls this.
    """
    found = []
    for container in containers(message):
        for attachment in getattr(container, "attachments", None) or []:
            if is_spoiler(attachment) and voice_seconds(attachment) is None and is_image(attachment):
                found.append(attachment)
    return found


def sticker_url(sticker):
    """A drawable address for a sticker, or None (a Lottie sticker is JSON)."""
    kind = getattr(getattr(sticker, "format", None), "name", "") or ""
    if kind == "lottie":
        return None
    url = getattr(sticker, "url", None)
    if url:
        return str(url)
    ident = getattr(sticker, "id", None)
    if ident is None:
        return None
    return "https://media.discordapp.net/stickers/%s.%s" % (ident, "gif" if kind == "gif" else "png")


def sticker_urls(message):
    urls = []
    for container in containers(message):
        for sticker in getattr(container, "stickers", None) or []:
            url = sticker_url(sticker)
            if url:
                urls.append(url)
    return urls


def poll_note(container):
    poll = getattr(container, "poll", None)
    if poll is None:
        return None
    # discord.py gives the question as text; the raw API as {"text": ...}.
    asked = getattr(poll, "question", None)
    question = clean_name(asked if isinstance(asked, str) else getattr(asked, "text", "") or "")
    every = list(getattr(poll, "answers", None) or [])
    answers = []
    for answer in every[:MAX_POLL_ANSWERS]:
        text = getattr(answer, "text", None) or getattr(getattr(answer, "media", None), "text", "") or ""
        if text:
            answers.append(clean_name(text))
    if len(every) > len(answers) and len(every) > MAX_POLL_ANSWERS:
        answers.append("+%d" % (len(every) - MAX_POLL_ANSWERS))
    return "[poll] " + (question or "poll") + (" · " + " / ".join(answers) if answers else "")


def notes(message, published=()):
    """Stickers, voice notes, spoilers and polls, in reading order.

    A spoiler that went as a covered picture (in `published`) needs no label:
    the picture itself says it is a spoiler.
    """
    found = []
    for container in containers(message):
        for sticker in getattr(container, "stickers", None) or []:
            found.append("[sticker] " + clean_name(getattr(sticker, "name", "") or "sticker"))
        for attachment in getattr(container, "attachments", None) or []:
            seconds = voice_seconds(attachment)
            if seconds is not None:
                found.append("[voice] " + clock(seconds))
            elif is_spoiler(attachment) and not any(attachment is sent for sent in published):
                found.append("[spoiler] " + clean_name(getattr(attachment, "filename", "") or "file"))
        poll = poll_note(container)
        if poll:
            found.append(poll)
    return found


def videos(message):
    """Video attachments that may travel as a short preview: not spoilers."""
    found = []
    for container in containers(message):
        for attachment in getattr(container, "attachments", None) or []:
            if is_video(attachment) and not is_spoiler(attachment):
                found.append(attachment)
    return found


def file_notes(message, published=()):
    """`[file] mod.jar (2.3 MB)` for every attachment that did not become a picture.

    `published` are the attachments that did: one that failed, or that its
    sender may not post as a picture, still says that something was sent.
    """
    done = {id(a) for a in published}
    found = []
    for container in containers(message):
        for attachment in getattr(container, "attachments", None) or []:
            if id(attachment) in done or is_spoiler(attachment) or voice_seconds(attachment) is not None:
                continue
            found.append("[%s] %s (%s)" % ("video" if is_video(attachment) else "file",
                                           clean_name(getattr(attachment, "filename", "") or "file"),
                                           human_size(getattr(attachment, "size", 0))))
            if len(found) >= MAX_NOTES:
                return found
    return found


def forwarded(message):
    """`[forwarded] what it said`, or None. A snapshot has no author: none is made up."""
    snapshots = getattr(message, "message_snapshots", None) or []
    if not snapshots:
        return None
    inside = [one_line(getattr(snap, "content", "") or "") for snap in snapshots]
    inside = [text for text in inside if text]
    return "[forwarded] " + " | ".join(inside) if inside else "[forwarded]"


def system_note(message):
    """`[pinned] Alice pinned a message`, or None for an ordinary message or reply."""
    kind = getattr(getattr(message, "type", None), "name", "") or ""
    if kind in ("default", "reply", ""):
        return None
    try:
        text = one_line(message.system_content or "")
    except Exception:  # noqa: BLE001
        text = ""
    if not text:
        author = getattr(getattr(message, "author", None), "display_name", None) or ""
        text = ("%s · %s" % (author, kind.replace("_", " "))).strip(" ·")
    return "[" + SYSTEM_TAGS.get(kind, "server") + "] " + text


def relative(epoch, now=None):
    """'in 2 h' / '3 d ago', rounded to the nearest, as Discord shows it."""
    delta = int(epoch - (time.time() if now is None else now))
    ahead, delta = delta >= 0, abs(delta)
    for size, unit in ((86400, "d"), (3600, "h"), (60, "min"), (1, "s")):
        if delta >= size or unit == "s":
            amount = int(round(delta / float(size)))
            return ("in %d %s" if ahead else "%d %s ago") % (amount, unit)
    return "now"


def timestamps(text, now=None):
    """`<t:1755800000:R>` and friends as a player can read them (UTC)."""
    def one(match):
        try:
            stamp = time.gmtime(int(match.group(1)))
        except (ValueError, OverflowError, OSError):
            return match.group(0)
        style = match.group(2) or "f"
        if style in "tT":
            return time.strftime("%H:%M UTC", stamp)
        if style in "dD":
            return time.strftime("%d/%m/%Y", stamp)
        if style == "R":
            return relative(int(match.group(1)), now)
        return time.strftime("%d/%m/%Y %H:%M UTC", stamp)
    return TIMESTAMP.sub(one, text or "")


SPOILER = re.compile(r"\|\|(.+?)\|\|", re.S)


def hide_spoilers(text):
    """`||the ending||` reads `[spoiler]`: the same rule as a spoiler picture.

    For a chat that cannot cover text until clicked (the old tellraw path, a
    player without the mod): printing it is giving it away (found 21-dic: only
    spoiler files were hidden).
    """
    return SPOILER.sub("[spoiler]", text or "")


def compose(text, message, tokens=(), published=(), covered=False):
    """The line for the game: forward, text, pictures, labels and files, in that order.

    `covered`: the line goes to a community, whose server hides spoilers from
    players without the mod, so the `||bars||` stay for the mod to cover.
    Otherwise they read `[spoiler]` here, forwards included.
    """
    system = system_note(message)
    if system:
        return system
    keep = (lambda part: part) if covered else (lambda part: part and hide_spoilers(part))
    parts = [keep(forwarded(message)), keep(timestamps(text))]
    parts += list(tokens)
    parts += notes(message, published)
    parts += file_notes(message, published)
    return " ".join(part for part in parts if part and part.strip())


# ------------------------------------------------------------------ replies

MARKDOWN = re.compile(r"([\\*_~`|>\[\]()#-])")


def escape(text):
    """Text that Discord shows as written, never as formatting or a link."""
    return MARKDOWN.sub(r"\\\1", text or "")


def reply_header(name, quote, url=None, width=120):
    """The small line over a reply that came from the game.

    A webhook cannot reply in Discord. What it can do is what the old bot did:
    a small `-# ↪ Name · what they said` line, with the name a link to the
    message being answered, so it is one click away even though it is not
    threaded. Without a link (the message was never in Discord, or the hub
    restarted since) it is the same line, just not clickable.
    """
    # A quoted `@Alice` must not ping Alice a second time: the zero-width
    # space keeps the name readable and out of reach of the mention rules.
    quote = one_line(quote).replace("@", "@\u200b")
    if len(quote) > width:
        quote = quote[:width - 1].rstrip() + "…"
    who = escape(one_line(name)) or "?"
    head = ("[%s](%s)" % (who, url)) if url else ("**%s**" % who)
    return "-# ↪ %s · %s" % (head, escape(quote)) if quote else "-# ↪ %s" % head
