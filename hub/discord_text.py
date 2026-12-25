"""What Discord's text means in the game, and the game's text in Discord.

Discord writes things for its own client: `<:kekw:1234>` for an emoji,
`<@5678>` for a person. A Minecraft chat line has to read well for a player
with or without the mod, so they become `:kekw:` and `@Alice` (Alice's
Minecraft name when her accounts are linked). The other way, `:kekw:` and
`@Alice` typed in the game become the emoji and a real ping.

The same rules MineWave's bot has followed since June, with two changes that
make them work for any community: the community's own emojis travel as
`:name:` (the mod draws them, and a player without it can read them), and a
person's Minecraft name comes from `/link` instead of a hand-kept list.

Pure functions: the bridge looks things up, these only rewrite text.
"""
import re

EMOJI = re.compile(r"<(a?):(\w{1,32}):(\d{5,25})>")
USER = re.compile(r"<@!?(\d{5,25})>")
ROLE = re.compile(r"<@&(\d{5,25})>")
CHANNEL = re.compile(r"<#(\d{5,25})>")
# A Discord emoji saved by a player, as the mod writes it.
SAVED = re.compile(r":([A-Za-z0-9_]{1,64}):\s*\[dmo:(\d{1,20})\.(png|gif)\]")
SHORTCODE = re.compile(r":([A-Za-z0-9_]{1,32}):")
# A picture as the mod writes it in chat: [img:file:WxH].
IMAGE = re.compile(r"\[img:([A-Za-z0-9_.-]{1,128}):\d{1,5}x\d{1,5}\]")
# `@name` not glued to a word (so an e-mail address is left alone).
AT_NAME = re.compile(r"(?<![\w@])@([A-Za-z0-9_.]{1,32})")


def emoji_ids(text):
    """[(animated, name, id)] of every custom emoji in a Discord message."""
    return [(m.group(1) == "a", m.group(2), m.group(3)) for m in EMOJI.finditer(text or "")]


def mentioned(text):
    """(user ids, role ids, channel ids) a Discord message names."""
    text = text or ""
    return ([m.group(1) for m in USER.finditer(text)], [m.group(1) for m in ROLE.finditer(text)],
            [m.group(1) for m in CHANNEL.finditer(text)])


def to_game(text, *, own=(), external=None, users=None, roles=None, channels=None):
    """Discord text as a chat line.

    own: ids of the community's own emojis (they become `:name:`).
    external: emoji id -> stored picture, for emojis from other servers
        (`:name: [emo:file:id]`, the mod draws it; without one, `:name:`).
    users/roles/channels: id -> name. Unknown ids stay as they are: ugly, but
        honest about who was meant.
    """
    own, external = set(own), external or {}
    users, roles, channels = users or {}, roles or {}, channels or {}

    def emoji(match):
        name, eid = match.group(2), match.group(3)
        if eid in own or eid not in external or not external[eid]:
            return ":%s:" % name
        return ":%s: [emo:%s:%s]" % (name, external[eid], eid)

    text = EMOJI.sub(emoji, text or "")
    text = USER.sub(lambda m: "@" + users[m.group(1)] if m.group(1) in users else m.group(0), text)
    text = ROLE.sub(lambda m: "@" + roles[m.group(1)] if m.group(1) in roles else m.group(0), text)
    return CHANNEL.sub(lambda m: "#" + channels[m.group(1)] if m.group(1) in channels else m.group(0), text)


def unique_aliases(candidates):
    """alias (lowercase) -> Discord id, only for names exactly one person has.

    candidates: what discord_directory.mention_candidates returns. A name two
    people answer to pings nobody: guessing would ping the wrong one.
    """
    owners = {}
    for entry in candidates:
        for alias in {entry.get("name"), entry.get("display"), entry.get("ign")}:
            if alias:
                key = alias.lower()
                owners[key] = entry["id"] if owners.get(key, entry["id"]) == entry["id"] else None
    return {alias: who for alias, who in owners.items() if who}


def glyphs_to_shortcodes(text, glyphs):
    """The mod writes an emote as its glyph (a private-use character): `:name:`
    is what Discord can be told. A glyph nobody knows stays as it is."""
    if not glyphs or not text:
        return text
    return "".join(":%s:" % glyphs[ch] if ch in glyphs else ch for ch in text)


def to_discord(text, *, emojis=None, aliases=None, media="", glyphs=None):
    """A chat line as Discord text.

    glyphs: private-use character -> emote name, from this hub's manifest.
        Retired glyphs too (an emoji re-uploaded under a new code): their name
        still finds the live emoji, and a deleted one stays readable `:Name:`
        instead of a box.
    emojis: lowercase name -> (animated, id) of the community's emojis.
    aliases: what unique_aliases gives; `@name` becomes a real mention.
    media: where this hub serves pictures; [img:...] becomes its address,
        which Discord shows as the picture.
    """
    emojis, aliases = emojis or {}, aliases or {}
    if media:
        text = IMAGE.sub(lambda m: "\n" + media.rstrip("/") + "/" + m.group(1), text or "").strip()
    text = SAVED.sub(lambda m: "<%s:%s:%s>" % ("a" if m.group(3) == "gif" else "", m.group(1), m.group(2)),
                     text or "")
    text = glyphs_to_shortcodes(text, glyphs)

    def shortcode(match):
        found = emojis.get(match.group(1).lower())
        if found is None:
            return match.group(0)
        animated, eid = found
        return "<%s:%s:%s>" % ("a" if animated else "", match.group(1), eid)

    text = SHORTCODE.sub(shortcode, text)
    return AT_NAME.sub(lambda m: "<@%s>" % aliases[m.group(1).lower()]
                       if m.group(1).lower() in aliases else m.group(0), text)
