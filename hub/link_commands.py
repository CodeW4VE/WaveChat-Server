"""`/link` and `/unlink` in Discord: the other half of linking accounts.

Discord only tells the bot who ran a command, which is why this half lives
here: the bot vouches for the Discord account, W4VE checks the code that the
game handed the same person. What a command answers is decided by plain
functions, so it can be tested without a Discord connection; `install` only
wires them to the bot.

Every answer is ephemeral: a link code in a public channel is a code anybody
can type first.
"""
import asyncio
import re

from .authority_client import AuthorityUnavailable, LinkThrottled
from .core_store import Denied

HOW = ("In Minecraft, type **/link** on the server. It gives you a code; "
       "then run **/link** here with that code.")


CODE_SHAPE = re.compile(r"[2-9A-HJKMNP-Z]{6}")


def looks_like_code(text):
    """Six of the right characters, however they were typed.

    Checked before W4VE is asked, so a typo is explained and does not spend
    one of the five tries that exist to stop guessing.
    """
    return bool(CODE_SHAPE.fullmatch(re.sub(r"[\s-]", "", str(text)).upper()))


def link_answer(authority, discord_id, discord_name, code=None):
    """What `/link [code]` says to the person who ran it."""
    try:
        if code and not looks_like_code(code):
            raise ValueError("not a link code")
        if code:
            link = authority.discord_link_confirm(code, discord_id, discord_name)
            lines = ["Linked: this Discord account is now **%s** in Minecraft. "
                     "`/unlink` undoes it." % link["minecraft_name"]]
            for old in link.get("replaced", []):
                if old["discord_id"] == discord_id:
                    lines.append("It replaces your old link to **%s**." % old["minecraft_name"])
                else:
                    lines.append("**%s** was linked to another Discord account before; "
                                 "that account has been told." % old["minecraft_name"])
            return "\n".join(lines)
        current = authority.discord_link_status(discord_id)
        fresh = authority.discord_link_code(discord_id, discord_name)
        lines = []
        if current:
            lines.append("You are linked to **%s**. Linking again replaces it." % current["minecraft_name"])
        lines.append("Your code: **%s** (10 minutes). In Minecraft, type `/link %s`."
                     % (fresh["code"], fresh["code"]))
        lines.append("Or the other way round: " + HOW)
        return "\n".join(lines)
    except LinkThrottled:
        return "Too many wrong codes. Wait a few minutes and try again."
    except Denied:
        return "That code is not valid or has expired. " + HOW
    except ValueError:
        return "That does not look like a link code (it is six letters and numbers, like `4K7-29P`)."
    except AuthorityUnavailable:
        return "Linking is not available right now. Try again in a minute."


def replaced_notices(link):
    """Who to tell that a new link took theirs away, and what to say.

    Only the Discord side can be told (the bot can write to it; a player may
    not be online). Whoever made the new link already knows, so it is the
    other Discord account, when there is one, that hears about it."""
    notices = []
    for old in link.get("replaced", []):
        if old["discord_id"] == link["discord_id"]:
            continue
        notices.append((old["discord_id"],
                        "Heads up: the Minecraft account **%s** is now linked to a different Discord "
                        "account, so it is no longer linked to this one. If you did that, there is "
                        "nothing to do. If you did not, tell an admin of the server, and run "
                        "**/link** on the server to link it back." % old["minecraft_name"]))
    return notices


def unlink_answer(authority, discord_id):
    try:
        if authority.discord_unlink(discord_id):
            return "Unlinked. Your Minecraft and Discord accounts are separate again."
        return "This Discord account is not linked to anything."
    except AuthorityUnavailable:
        return "Linking is not available right now. Try again in a minute."


def elsewhere_answer(home_name):
    return ("Linking for this community happens in **%s**, where its chat is. "
            "Run /link there." % home_name)


def install(client, authority, home=lambda: None):
    """Register the commands on a discord.py Client. Returns its command tree.

    `home` gives the Discord server this community lives in (the one with
    the bridge channel). A bot that was also invited somewhere else answers
    there with where to go, instead of changing this community's links.
    """
    from discord import app_commands
    import discord

    tree = app_commands.CommandTree(client)

    async def answer(interaction, function, *args):
        guild = home()
        if guild is not None and interaction.guild_id != guild.id:
            await interaction.response.send_message(elsewhere_answer(guild.name), ephemeral=True)
            return
        # Discord gives three seconds for the first answer; W4VE may take
        # longer, and a link that was made must not look like it failed.
        await interaction.response.defer(ephemeral=True, thinking=True)
        # The authority is a local HTTP call: off the event loop.
        text = await asyncio.get_running_loop().run_in_executor(None, function, authority, *args)
        await interaction.edit_original_response(content=text)

    @tree.command(name="link", description="Link your Minecraft account to this Discord account")
    @app_commands.describe(code="The code Minecraft gave you, if you already have one")
    async def link(interaction: discord.Interaction, code: str = None):
        user = interaction.user
        await answer(interaction, link_answer, str(user.id), user.display_name or user.name, code)

    @tree.command(name="unlink", description="Unlink your Minecraft account from this Discord account")
    async def unlink(interaction: discord.Interaction):
        await answer(interaction, unlink_answer, str(interaction.user.id))

    return tree


async def sync(tree, client, home=None):
    """Publish the commands to the community's Discord server, which is instant.

    A global sync takes up to an hour to show up, and the first thing somebody
    does after setting this up is try it. Without a known home (no bridge
    channel yet) every server the bot is in gets them, as before.
    """
    for guild in ([home] if home is not None else client.guilds):
        try:
            tree.copy_global_to(guild=guild)
            await tree.sync(guild=guild)
        except Exception as error:  # noqa: BLE001 - one guild must not stop the rest
            print("[wavechat] could not publish /link in %s: %s" % (guild.name, error))
