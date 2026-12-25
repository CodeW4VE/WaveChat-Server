"""Publish Discord emotes for one community, preserving every allocated glyph.

Registry first, assets second, atomic public manifest last. Retired emotes
keep their images for signs/books and stop appearing in suggestions. The bot's
guild is discovered from its bridge, or its only guild. No new setup steps.
"""
import hashlib
from contextlib import contextmanager
import json
import os
import re
import sys
import tempfile
import urllib.request
from pathlib import Path

from PIL import Image
from . import config

API = "https://discord.com/api/v10"
PUA_FIRST, PUA_LAST = 0xE000, 0xF8FF
MANIFEST, REGISTRY = "manifest.json", "registry.json"
MAX_DOWNLOAD = 8 * 1024 * 1024
ID = re.compile(r"[0-9]{1,20}")
NAME = re.compile(r"[A-Za-z0-9_]{1,32}")


def _get(path, token):
    request = urllib.request.Request(API + path, headers={
        "Authorization": "Bot " + token, "User-Agent": config.USER_AGENT})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def _download(url, destination):
    request = urllib.request.Request(url, headers={"User-Agent": config.USER_AGENT})
    with urllib.request.urlopen(request, timeout=30) as response:
        data = response.read(MAX_DOWNLOAD + 1)
    if len(data) > MAX_DOWNLOAD:
        raise ValueError("emoji exceeds 8 MiB")
    destination.write_bytes(data)
    return len(data)


def discover_guild(token, guild=None, channel=None):
    """Legacy override, bridge's guild, or bot's only guild; never guess."""
    if channel:
        if not ID.fullmatch(str(channel)):
            raise ValueError("invalid bridge channel")
        found = _get("/channels/%s" % channel, token).get("guild_id")
        if not found or not ID.fullmatch(str(found)):
            raise ValueError("the bridge is not a Discord server channel")
        if guild and str(guild) != str(found):
            raise ValueError("Discord guild override disagrees with the bridge channel")
        return str(found)
    if guild:
        if not ID.fullmatch(str(guild)):
            raise ValueError("invalid Discord guild override")
        return str(guild)
    guilds = _get("/users/@me/guilds?limit=2", token)
    if not isinstance(guilds, list) or len(guilds) != 1:
        raise ValueError("bot has no single Discord server; select the bridge channel by name")
    found = str(guilds[0].get("id", ""))
    if not ID.fullmatch(found):
        raise ValueError("invalid Discord guild response")
    return found


def fingerprint(entries):
    material = json.dumps(entries, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(material.encode()).hexdigest()[:12]


def _read(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or not isinstance(value.get("emotes"), list):
            raise ValueError("invalid emote record")
        return value
    except (ValueError, TypeError) as error:
        raise ValueError("%s is unreadable; refusing to renumber" % path.name) from error


def read_manifest(folder):
    path = Path(folder) / MANIFEST
    return _read(path) if path.exists() else {"version": "", "count": 0, "emotes": []}


def _validate(entries):
    ids, points = set(), set()
    for entry in entries:
        if not isinstance(entry, dict) or not ID.fullmatch(str(entry.get("id", ""))):
            raise ValueError("registry needs an emoji ID for every published codepoint")
        text = str(entry.get("codepoint", ""))
        point = int(text[2:], 16)
        if (not text.startswith("U+") or not PUA_FIRST <= point <= PUA_LAST
                or point in points or str(entry["id"]) in ids):
            raise ValueError("ambiguous registry; refusing to renumber")
        if not NAME.fullmatch(str(entry.get("name", ""))):
            raise ValueError("invalid emoji name")
        ids.add(str(entry["id"]))
        points.add(point)


def next_codepoint(existing):
    # Append even after holes in an imported manifest. Never fill an old gap.
    point = max((int(e["codepoint"][2:], 16) for e in existing), default=PUA_FIRST - 1) + 1
    if point > PUA_LAST:
        raise ValueError("the Private Use Area is full (6400 emotes)")
    return point


def _atomic_json(path, value):
    fd, temporary = tempfile.mkstemp(prefix="." + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=1)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o644 if path.name == MANIFEST else 0o600)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _asset(folder, emoji_id, suffix, legacy=None):
    """Validate off to the side; published files survive failed downloads."""
    destination = folder / (emoji_id + suffix)
    if not destination.exists():
        fd, name = tempfile.mkstemp(prefix=".emoji-", dir=folder)
        os.close(fd)
        temporary = Path(name)
        try:
            if (legacy and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}", str(legacy))
                    and (folder / legacy).is_file()):
                temporary.write_bytes((folder / legacy).read_bytes())
            else:
                _download("https://cdn.discordapp.com/emojis/%s%s?size=64" % (emoji_id, suffix), temporary)
            with Image.open(temporary) as source:
                if source.width > 512 or source.height > 512:
                    raise ValueError("emoji dimensions exceed 512 px")
                if suffix == ".png":
                    rgba = source.convert("RGBA")
                    box = rgba.getchannel("A").getbbox()
                    (rgba.crop(box) if box else rgba).save(temporary, format="PNG", optimize=True)
                elif source.format != "GIF":
                    raise ValueError("animated emoji is not a GIF")
            os.chmod(temporary, 0o644)
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
    return destination.name, hashlib.sha256(destination.read_bytes()).hexdigest()


@contextmanager
def _publisher_lock(folder):
    """OS-owned lock: released after a crash, shared by timer/manual sync."""
    with (folder / ".publish.lock").open("a+b") as handle:
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def sync(token=None, guild=None, folder=None, channel=None):
    token = token or config.DISCORD_TOKEN
    if not token:
        print("[emotes] no Discord token; nothing to publish")
        return 0
    folder = Path(folder or config.EMOTE_DIR)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        with _publisher_lock(folder):
            return _sync(token, guild, folder, channel)
    except OSError as error:
        print("[emotes] storage busy or unavailable: %s" % error, file=sys.stderr)
        return 1


def _sync(token=None, guild=None, folder=None, channel=None):
    token = token or config.DISCORD_TOKEN
    if not token:
        print("[emotes] no Discord token; nothing to publish")
        return 0
    folder = Path(folder or config.EMOTE_DIR)
    try:
        guild = discover_guild(token, guild or config.DISCORD_GUILD,
                               config.DISCORD_CHANNEL if channel is None else channel)
        folder.mkdir(parents=True, exist_ok=True)
        registry_path = folder / REGISTRY
        record = _read(registry_path) if registry_path.exists() else read_manifest(folder)
        if record.get("guild") and str(record["guild"]) != guild:
            raise ValueError(
                "emote storage belongs to another Discord community (%s, not %s); refusing to replace "
                "it. If this server moved to a new Discord on purpose, move %s aside and the emojis of "
                "the new one are published on the next start" % (record["guild"], guild, folder))
        entries = record["emotes"]
        _validate(entries)
        if registry_path.exists() and (folder / MANIFEST).exists():
            published = read_manifest(folder)["emotes"]
            _validate(published)
            reserved = {str(e["id"]): e["codepoint"] for e in entries}
            if any(reserved.get(str(e["id"])) != e["codepoint"] for e in published):
                raise ValueError("registry disagrees with published glyphs; restore them together")
        emojis = _get("/guilds/%s/emojis" % guild, token)
        if not isinstance(emojis, list):
            raise ValueError("invalid emoji list")
        seen = set()
        for emoji in emojis:
            if not isinstance(emoji, dict):
                raise ValueError("invalid emoji list entry")
            eid = str(emoji.get("id", ""))
            if not ID.fullmatch(eid) or not NAME.fullmatch(str(emoji.get("name", ""))) or eid in seen:
                raise ValueError("invalid emoji list entry")
            seen.add(eid)
        by_id = {str(e["id"]): e for e in entries}
        for emoji in sorted(emojis, key=lambda e: int(e["id"])):
            eid = str(emoji["id"])
            if eid not in by_id:
                entry = {"id": eid, "codepoint": "U+%04X" % next_codepoint(entries)}
                entries.append(entry)
                by_id[eid] = entry
            by_id[eid].update(name=emoji["name"], animated=bool(emoji.get("animated")))
        for entry in entries:
            entry["active"] = str(entry["id"]) in seen
            entry["retired"] = not entry["active"]
        entries.sort(key=lambda e: int(e["codepoint"][2:], 16))
        # Reserve first: a crash or failed asset must not erase allocations.
        _atomic_json(registry_path, {"schema": 1, "guild": guild, "emotes": entries})
        published = []
        for entry in entries:
            item = dict(entry)
            item["file"], item["sha256"] = _asset(folder, str(item["id"]), ".png", item.get("file"))
            if item["animated"]:
                item["gif"], item["gif_sha256"] = _asset(folder, str(item["id"]), ".gif", item.get("gif"))
            else:
                item.pop("gif", None)
                item.pop("gif_sha256", None)
            published.append(item)
        manifest = {"version": fingerprint(published), "guild": guild,
                    "count": len(published), "active_count": len(seen), "emotes": published}
        _atomic_json(folder / MANIFEST, manifest)
        print("[emotes] %d active, %d retained, guild discovered" % (len(seen), len(entries) - len(seen)))
        return 0
    except (OSError, ValueError, TypeError, KeyError) as error:
        print("[emotes] %s" % error, file=sys.stderr)
        return 1


def import_bot_registry(registry_file, pictures, folder=None):
    """Take over the codepoints of a bot that already published emotes.

    MineWave's old bot kept `emote_registry.json` ({emoji id: {name, codepoint,
    animated, active}}) and its pictures as `<name>.png`/`.gif`. Every client
    out there has those codepoints cached, and the mod even ships some of them
    baked in ("Sadge" is U+E022): starting the hub empty would renumber them and
    swap every emote in everybody's chat. So the hub starts from that registry,
    every codepoint kept, retired ones included, and reuses the pictures instead
    of asking Discord for emojis that may no longer exist there.

    Refuses to touch a folder that already has a registry: this is a one-time
    move, not a merge.
    """
    folder = Path(folder or config.EMOTE_DIR)
    pictures = Path(pictures)
    if (folder / REGISTRY).exists():
        raise ValueError("%s already exists; the import is only for a fresh hub" % (folder / REGISTRY))
    try:
        legacy = json.loads(Path(registry_file).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError("cannot read the bot's registry: %s" % error) from error
    if not isinstance(legacy, dict) or not legacy:
        raise ValueError("the bot's registry is not {emoji id: entry}")
    entries = []
    for eid, old in legacy.items():
        if not isinstance(old, dict):
            raise ValueError("invalid entry for emoji %s" % eid)
        active = bool(old.get("active", True))
        entry = {"id": str(eid), "codepoint": str(old.get("codepoint", "")),
                 "name": str(old.get("name", "")), "animated": bool(old.get("animated")),
                 "active": active, "retired": not active}
        stem = entry["name"].lower()
        if (pictures / (stem + ".png")).is_file():
            entry["file"] = stem + ".png"
        if entry["animated"] and (pictures / (stem + ".gif")).is_file():
            entry["gif"] = stem + ".gif"
        entries.append(entry)
    _validate(entries)
    missing = [e["name"] for e in entries if not e["active"] and "file" not in e]
    if missing:
        # A retired emoji is usually gone from Discord: without its picture
        # the first publication would fail trying to download it.
        raise ValueError("no picture for retired emotes: " + ", ".join(sorted(missing)))
    folder.mkdir(parents=True, exist_ok=True)
    for entry in entries:
        for key in ("file", "gif"):
            if key in entry:
                target = folder / entry[key]
                if not target.exists():
                    target.write_bytes((pictures / entry[key]).read_bytes())
    entries.sort(key=lambda e: int(e["codepoint"][2:], 16))
    _atomic_json(folder / REGISTRY, {"schema": 1, "emotes": entries})
    return len(entries)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "import-bot":
        try:
            count = import_bot_registry(sys.argv[2], sys.argv[3])
        except ValueError as error:
            print("[emotes] %s" % error, file=sys.stderr)
            raise SystemExit(1)
        print("[emotes] %d codepoints taken over; run the publisher once to write the manifest" % count)
        raise SystemExit(0)
    if len(sys.argv) > 1:
        print("usage: python -m hub.emotes [import-bot <emote_registry.json> <pictures folder>]",
              file=sys.stderr)
        raise SystemExit(2)
    raise SystemExit(sync())
