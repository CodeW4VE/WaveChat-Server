"""Who can send what where, asked of Discord itself: no IDs, no category names.

The old bot answered these with two category names written in its code
(`general channels`, `members cave`) and three role IDs (`_WC_ROLES`). Neither
travels to another community, and both are things Discord already knows:
channel by channel, it computes what each member may do. So the question is
asked of Discord, for the player in front of us, found through their W4VE
account link. A name somebody typed into a profile never grants anything.

Kept free of discord.py imports so it can be tested with plain objects.
"""
import asyncio
import re

from . import config

ALIAS = re.compile(r"[A-Za-z0-9_.]{1,32}")


def bridge_channel(client):
    try:
        return client.get_channel(int(config.DISCORD_CHANNEL))
    except (TypeError, ValueError):
        return None


async def _blocking(function, *args):
    return await asyncio.get_running_loop().run_in_executor(None, function, *args)


async def linked_member(guild, links, subject):
    """The Discord member a Minecraft account is linked to, or None."""
    if guild is None or links is None or not subject:
        return None
    try:
        rows = await _blocking(lambda: links.links(subjects=[subject]))
    except Exception:                   # noqa: BLE001 - no link is the safe answer
        return None
    if not rows:
        return None
    member_id = int(rows[0]["discord_id"])
    member = guild.get_member(member_id)
    if member is None:
        try:
            member = await guild.fetch_member(member_id)
        except Exception:               # noqa: BLE001 - left the server, or hidden
            return None
    return member


def selectable_channels(guild, member, me, bridge_id=None):
    """Channels this player may post a picture to, best first.

    Without a link the player is treated as somebody with only the public
    role: they still get the channels everybody can post in, and nothing more.
    """
    viewer = member if member is not None else guild.default_role
    found = []
    for channel in guild.text_channels:
        player = channel.permissions_for(viewer)
        bot = channel.permissions_for(me)
        if not (player.view_channel and player.send_messages and player.attach_files):
            continue
        if not (bot.view_channel and bot.send_messages and bot.embed_links):
            continue
        category = channel.category
        found.append(({"id": str(channel.id), "name": channel.name,
                       "category": category.name if category is not None else "",
                       "bridge": str(channel.id) == str(bridge_id)},
                      (0 if str(channel.id) == str(bridge_id) else 1,
                       category.position if category is not None else -1,
                       channel.position, channel.name.lower())))
    found.sort(key=lambda item: item[1])
    return [item[0] for item in found]


def can_send_media(channel, author):
    """May this Discord message carry pictures into the game?

    Roles chosen in the configuration win when there are any; otherwise it is
    whoever Discord lets attach files in the bridge channel, which is the rule
    the community already set without knowing it was setting this one.
    """
    roles = {str(role) for role in (config.DISCORD_MEDIA_ROLES or [])}
    if roles:
        return any(str(role.id) in roles for role in getattr(author, "roles", []))
    try:
        return bool(channel.permissions_for(author).attach_files)
    except Exception:                   # noqa: BLE001 - a webhook or a stranger
        return False


async def mention_candidates(guild, channel, links):
    """Who `@` can complete to: members who can see the bridge channel.

    Without Discord's privileged members intent the bot knows the members it
    has seen, which is most of the people who talk. Asking every admin to
    switch that intent on in the developer portal is exactly the kind of step
    this exists to remove.
    """
    members = [member for member in guild.members
               if not getattr(member, "bot", False) and channel.permissions_for(member).view_channel]
    linked = {}
    ids = [str(member.id) for member in members]
    for start in range(0, len(ids), 400):
        try:
            rows = await _blocking(lambda part=ids[start:start + 400]: links.links(discord_ids=part))
        except Exception:               # noqa: BLE001 - names still work without IGNs
            rows = []
        linked.update({row["discord_id"]: row["minecraft_name"] for row in rows})
    out, owners = [], {}
    for member in members:
        name = str(getattr(member, "name", "") or "").strip()
        if not name or len(name) > 32:
            continue
        display = str(getattr(member, "display_name", "") or name).strip()[:64]
        ign = linked.get(str(member.id), "")
        entry = {"id": str(member.id), "name": name, "display": display, "ign": ign}
        out.append(entry)
        for alias in dict.fromkeys((name, display, ign)):
            if alias and ALIAS.fullmatch(alias):
                key = alias.lower()
                owners[key] = entry["id"] if owners.get(key, entry["id"]) == entry["id"] else None
    for entry in out:
        entry["mention"] = next((alias for alias in (entry["display"], entry["name"], entry["ign"])
                                 if alias and owners.get(alias.lower()) == entry["id"]), entry["name"])
    out.sort(key=lambda item: (item["name"].lower(), item["id"]))
    return out
