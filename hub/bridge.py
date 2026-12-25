"""The Discord bridge: the part that used to be somebody else's bot.

For a year this was fifteen patches injected into MineWave's ChatBridge, into
a `bot.py` of 8714 lines that lived inside a container and in no repository.
It worked, and exactly one person on earth could install it.

Here it is a guest of the hub. Two directions, and neither of them needs
anything installed on the Minecraft server:

- **Game to Discord**: the guardian is already reading the console, so a chat
  line is one regex away. It goes out through a **webhook**, which is what lets
  each message carry the player's own name and face instead of all of them
  coming from one bot.
- **Discord to game**: the bot reads its channel and asks the guardian to write
  a `tellraw`. Images and GIFs become a `[img:...]` token, which the mod draws
  and anybody without the mod reads as text.

Both halves are optional and independent. No token means no bridge and a hub
that works; a bridge with no webhook still talks, with the bot's own face.

⚠️ Discord's **Message Content Intent** has to be on, or every message arrives
empty and nothing says why. `w4ve configure` says so while asking for the token.
"""

import asyncio
import json
import re
import time
from pathlib import Path

from . import catchup, config
from .guardian import Guardian

# `<Nick> hello` in vanilla, and the same line with a prefix in front of it,
# which is what a server with styled chat or a proxy produces.
CHAT_LINE = re.compile(r"^((?:\[[^\]]*\]:?\s*)*)<([A-Za-z0-9_]{1,16})>\s(.+)$")

# ⚠️ A line that came in over RCON is not somebody talking. Console tools print
# `[Rcon] [Server thread/INFO]: <Nick> ...`, and treating that as chat means
# anybody with the RCON password can put words in a player's mouth on Discord.
# It is also how a bridge feeds itself its own messages for ever.
NOT_A_PLAYER = re.compile(r"\bRcon\b", re.IGNORECASE)

# Joining and leaving, which is most of what a bridge is for on a small server.
JOINED = re.compile(r"^(?:\[[^\]]*\]:?\s*)*([A-Za-z0-9_]{1,16}) joined the game\s*$")
LEFT = re.compile(r"^(?:\[[^\]]*\]:?\s*)*([A-Za-z0-9_]{1,16}) left the game\s*$")
DEATH_HINT = re.compile(r"^(?:\[[^\]]*\]:?\s*)*([A-Za-z0-9_]{1,16}) (was|died|drowned|blew|hit|fell|burned|starved|suffocated|withered|went|walked|discovered|experienced|tried)\b")

# What the mod draws in place of an image. Anybody without the mod sees the
# token as plain text, which is why the bridge can send it to everybody.
IMAGE_TOKEN = "[img:%s:%dx%d]"

# "Alice joined smp", "Alice left smp", "Alice was slain by Zombie": lines about a player.
PLAYER_EVENT = re.compile(r"^([A-Za-z0-9_]{1,16}) ((?:joined|left|was|died|drowned|blew|hit|fell|burned|starved|"
                          r"suffocated|withered|went|walked|discovered|experienced|tried)\b.*)$")

# A face for the webhook. Nothing is stored: it is a URL Discord fetches.
FACE_URL = "https://mc-heads.net/avatar/%s/64"


_GLYPHS = {"mtime": None, "map": {}}


def glyph_names():
    """Private-use character -> emote name, from the manifest this hub publishes.

    The mod sends an emote as its glyph; Discord needs `:name:`. Retired
    glyphs stay in the map: clients keep sending them (some are baked into the
    jar), and their name still finds the emoji that replaced them. Re-read only
    when the manifest changes."""
    path = Path(config.EMOTE_DIR) / "manifest.json"
    try:
        mtime = path.stat().st_mtime
    except OSError:
        _GLYPHS.update(mtime=None, map={})
        return _GLYPHS["map"]
    if mtime != _GLYPHS["mtime"]:
        try:
            found = {}
            for entry in json.loads(path.read_text(encoding="utf-8")).get("emotes", []):
                point = int(str(entry["codepoint"])[2:], 16)
                if 0xE000 <= point <= 0xF8FF and re.fullmatch(r"[A-Za-z0-9_]{1,32}", str(entry["name"])):
                    found[chr(point)] = str(entry["name"])
            _GLYPHS.update(mtime=mtime, map=found)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass                    # a manifest being rewritten: keep the last good map
    return _GLYPHS["map"]


def parse_chat(line):
    """`<Nick> hello` -> (nick, text), or None. Kept pure so it can be tested."""
    found = CHAT_LINE.match(line.strip())
    if not found or NOT_A_PLAYER.search(found.group(1)):
        return None
    return (found.group(2), found.group(3))


def parse_event(line):
    """A join, a leave or a death, as (kind, who, text) or None."""
    text = line.strip()
    found = JOINED.match(text)
    if found:
        return ("joined", found.group(1), "%s joined" % found.group(1))
    found = LEFT.match(text)
    if found:
        return ("left", found.group(1), "%s left" % found.group(1))
    found = DEATH_HINT.match(text)
    if found:
        # The message is Minecraft's own wording, which is the whole charm of
        # a death message. Only the name is picked out, for the face.
        cut = text.rfind("]: ")
        return ("death", found.group(1), text[cut + 3:] if cut >= 0 else text)
    return None


# The bridge this hub started, for the upload half to ask it things (which
# channels a player may post to, who `@` completes to). None without Discord.
CURRENT = None


class Bridge:
    """Runs alongside the hub, or does not run at all."""

    # Without notes on where it stopped (a bridge built piecemeal, as the
    # tests do) the feed simply starts from the newest line, as it always did.
    place = None
    client = None

    def __init__(self, root=None, links=None):
        self.root = root
        # W4VE's account links, when native chat is paired. `/link` is only
        # registered with them: without a paired server there is no way to
        # prove the Minecraft half.
        self.links = links
        self.tree = None
        self.guardian = Guardian(root=root, on_line=self._console)
        self.client = None
        self.loop = None
        self.webhook_url = ""
        self.started = 0.0
        self.sent_out = 0
        self.sent_in = 0
        self.last_error = ""
        self._alias_map, self._alias_time = {}, 0.0
        # The community's message store, when native chat runs: Discord then
        # talks to every server through it instead of this server's console.
        self.native = None
        self._feed_task = None
        # hub message id -> the Discord message that shows it, so an edit or
        # a deletion in the game reaches the same message there.
        from collections import OrderedDict
        self._mirrored = OrderedDict()
        # Discord message id -> the hub message it became, the other way.
        self._from_discord = OrderedDict()
        # Discord message id -> hub message id for lines that went out, and
        # which emojis the bot has put on each, to mirror game reactions.
        self._mirrored_back = OrderedDict()
        self._discord_for_hub = {}
        self._bot_reactions = {}
        self._emoji_files = {}
        # Where the feed stopped and when the bridge was last alive, so what
        # was said while it was away still reaches Discord (and the game).
        self.place = catchup.State(config.DATA / "discord-bridge.json")
        self._ready_once = False
        self._emote_sync = None
        # Discord messages already passed to the game: catching up must not
        # send twice what on_message delivered while history was being read.
        self._passed = OrderedDict()

    # ---------------------------------------------------------------- status

    def state(self):
        return {
            "running": self.client is not None,
            "guardian": self.guardian.connected,
            "to_discord": self.sent_out,
            "to_game": self.sent_in,
            "error": self.last_error,
        }

    # --------------------------------------------------------------- startup

    async def start(self):
        """Start what can be started, and say what could not."""
        if not config.DISCORD_TOKEN or not config.DISCORD_CHANNEL:
            return False
        try:
            import discord
        except ImportError:
            self.last_error = ("discord.py is not installed, so the bridge is "
                               "off. `pip install discord.py`")
            print("[wavechat] " + self.last_error)
            return False

        self.loop = asyncio.get_running_loop()
        self.guardian.start()

        intents = discord.Intents.default()
        # Without this the bot sees every message as empty, and the only
        # symptom is a bridge that carries nothing in one direction.
        intents.message_content = True
        client = discord.Client(intents=intents)
        if self.links is not None:
            from . import link_commands
            self.tree = link_commands.install(client, self.links, home=lambda: self._guild()[1])
            self.links.link_listeners.append(self._link_replaced)

        @client.event
        async def on_ready():
            print("[wavechat] bridge connected to Discord as %s" % client.user)
            await self._find_webhook(client)
            first, self._ready_once = not self._ready_once, True
            if self.native is not None and self._feed_task is None:
                self._feed_task = asyncio.create_task(self._feed())
            # On every ready, not only the first: a reconnection that could
            # not resume is also a gap in what reached the game.
            asyncio.create_task(self._discord_catchup(first))
            if first:
                # The community's emojis as glyphs, from the start; before,
                # somebody had to run `python -m hub.emotes` by hand.
                self._sync_emotes(delay=0)
            if self.tree is not None:
                from . import link_commands
                await link_commands.sync(self.tree, client, self._guild()[1])

        @client.event
        async def on_guild_emojis_update(guild, before, after):
            _, home = self._guild()
            if home is not None and guild.id == home.id:
                self._sync_emotes()

        @client.event
        async def on_message_edit(before, after):
            if self.native is None or after.id not in self._from_discord:
                return
            body = (await self._readable(after, (after.content or "").strip())).replace("\n", " ")[:400]
            if body:
                await self._change(after.author, after.id, body)

        @client.event
        async def on_raw_reaction_add(payload):
            await self._reaction_from_discord(payload, True)

        @client.event
        async def on_raw_reaction_remove(payload):
            await self._reaction_from_discord(payload, False)

        @client.event
        async def on_raw_message_delete(payload):
            if self.native is not None and payload.message_id in self._from_discord:
                await self._change(None, payload.message_id, None)

        @client.event
        async def on_message(message):
            if message.author.bot or str(message.channel.id) != str(config.DISCORD_CHANNEL):
                return
            await self._to_game(message)
            self._read_up_to(message.id)

        self.client = client
        self.started = time.time()
        global CURRENT
        CURRENT = self
        asyncio.create_task(self._run(client))
        asyncio.create_task(self._heartbeat())
        return True

    async def _heartbeat(self):
        """Say, every few seconds, that the bridge is alive and where it is."""
        while True:
            self.place.save()
            await asyncio.sleep(catchup.BEAT)

    def _read_up_to(self, discord_id):
        if self.place is None:
            return
        if self.place.last_discord_id is None or discord_id > self.place.last_discord_id:
            self.place.last_discord_id = discord_id

    def _sync_emotes(self, delay=5.0):
        """Publish the community's emojis as glyphs again, once the changes settle.

        Discord sends one update per emoji added or renamed; somebody uploading
        ten emojis gets one publication, not ten."""
        if self._emote_sync is not None and not self._emote_sync.done():
            self._emote_sync.cancel()

        async def later():
            await asyncio.sleep(delay)
            from . import emotes
            _, guild = self._guild()
            result = await asyncio.get_running_loop().run_in_executor(
                None, lambda: emotes.sync(guild=str(guild.id) if guild is not None else None))
            if result:
                self.last_error = "emojis could not be published again (the hub's console log says why)"
            else:
                print("[wavechat] the community's emojis were published again")

        self._emote_sync = asyncio.create_task(later())

    async def _run(self, client):
        try:
            await client.start(config.DISCORD_TOKEN)
        except Exception as error:      # noqa: BLE001 - anything here is fatal
            self.last_error = str(error)
            if type(error).__name__ == "PrivilegedIntentsRequired":
                # The one switch everybody misses, said where it is.
                # A bot token starts with its own id in base64, which is the
                # application's id: no need for the connection that failed.
                try:
                    import base64
                    head = config.DISCORD_TOKEN.split(".")[0]
                    app = base64.b64decode(head + "=" * (-len(head) % 4)).decode()
                except (ValueError, UnicodeError):
                    app = "<your application>"
                self.last_error = ("Discord refused the bot: turn ON \"Message Content Intent\" at "
                                   "https://discord.com/developers/applications/%s/bot and restart" % app)
            print("[wavechat] bridge could not start: %s" % self.last_error)
            self.client = None

    async def _find_webhook(self, client):
        """Use a webhook if we are allowed one, so players keep their faces.

        Discord splits the two things a bridge needs: a bot can reply to a
        message but always speaks as itself, and a webhook can wear any name
        and face but cannot reply. Faces win: seeing who said something matters
        more in a chat than threading does.
        """
        try:
            channel = client.get_channel(int(config.DISCORD_CHANNEL))
            if channel is None:
                return
            for hook in await channel.webhooks():
                if hook.name == "WaveChat":
                    self.webhook_url = hook.url
                    return
            hook = await channel.create_webhook(name="WaveChat")
            self.webhook_url = hook.url
        except Exception as error:      # noqa: BLE001
            # Not fatal: without a webhook everything still goes through, it
            # just all wears the bot's face.
            self.last_error = "no webhook (%s), messages will come from the bot" % error

    # ------------------------------------------------------- game -> Discord

    def _console(self, process, line):
        """Called from the guardian reader thread. Never blocks it."""
        if process != "server" or self.loop is None:
            return
        chat = parse_chat(line)
        if chat:
            # With a community, chat reaches Discord from the store, every
            # server's at once; reading it here as well would send it twice.
            if self.native is None:
                asyncio.run_coroutine_threadsafe(
                    self._to_discord(chat[0], chat[1]), self.loop)
            return
        event = parse_event(line)
        # With a community the companion already sends this server's joins,
        # leaves and deaths through the store, like every other server's.
        if event and self.native is None:
            asyncio.run_coroutine_threadsafe(
                self._to_discord(event[1], event[2], quiet=True), self.loop)

    async def _system_to_discord(self, label, body):
        """A server's own line: the player's when it is about a player, the bot's otherwise."""
        player = PLAYER_EVENT.match(body or "")
        if player:
            name, rest = player.group(1), player.group(2).strip()
            verb = rest.split()[0] if rest else ""
            if verb in ("joined", "left"):
                rest = "%s %s" % (verb, (label or "").upper())
            await self._to_discord(name + (" [%s]" % label if label else ""), "(%s)" % rest,
                                   quiet=True, face=name)
            return
        # Started, stopped, crashed: news of the server, said by the bot itself.
        if self.client is None:
            return
        try:
            import discord
            channel = self.client.get_channel(int(config.DISCORD_CHANNEL))
            if channel is not None:
                await channel.send("*(%s)*" % body, allowed_mentions=discord.AllowedMentions.none())
                self.sent_out += 1
        except Exception as error:      # noqa: BLE001
            self.last_error = str(error)

    async def _to_discord(self, who, text, quiet=False, face=None):
        if self.client is None:
            return
        try:
            import discord
            from . import avatars, discord_text
            files = []
            # Pictures travel as attachments, kept by Discord; the link to this
            # hub's media folder (kept a week) only when the file is gone.
            for name in discord_text.IMAGE.findall(text or ""):
                path = Path(config.MEDIA_DIR or "") / name
                if config.MEDIA_DIR and path.is_file() and len(files) < 10:
                    files.append(discord.File(str(path), filename=name))
            if files:
                attached = {f.filename for f in files}
                text = discord_text.IMAGE.sub(
                    lambda m: "" if m.group(1) in attached else m.group(0), text or "").strip()
            _, guild = self._guild()
            if guild is not None:
                emojis = {e.name.lower(): (bool(e.animated), str(e.id)) for e in guild.emojis}
                text = discord_text.to_discord(text, emojis=emojis, aliases=await self._aliases(),
                                               media=config.PUBLIC_URL.rstrip("/") + "/v1/media",
                                               glyphs=glyph_names())

            if self.webhook_url:
                webhook = discord.Webhook.from_url(
                    self.webhook_url, client=self.client)
                extra = {"files": files} if files else {}
                sent = await webhook.send(
                    wait=True,
                    **extra,
                    content=(text if not quiet else "*%s*" % text) if text or not files else None,
                    username=who,
                    # The bust MineWave has always shown, drawn by this hub
                    # (4-nov); the plain face only when there is no address.
                    avatar_url=avatars.url_for(face or who, FACE_URL % (face or who)),
                    # `@Alice` pings Alice, as it always has on MineWave; a
                    # player can never make it ping everybody or a role.
                    allowed_mentions=discord.AllowedMentions(
                        everyone=False, roles=False, users=True, replied_user=False))
            else:
                channel = self.client.get_channel(int(config.DISCORD_CHANNEL))
                if channel is None:
                    return
                sent = await channel.send(
                    "**%s**: %s" % (who, text),
                    **({"files": files} if files else {}),
                    allowed_mentions=discord.AllowedMentions(
                        everyone=False, roles=False, users=True, replied_user=False))
            self.sent_out += 1
            return getattr(sent, "id", None)
        except Exception as error:      # noqa: BLE001
            self.last_error = str(error)
            return None

    # ------------------------------------------------------- Discord -> game

    async def _feed(self):
        """Every server's chat, as it reaches the community, into Discord;
        and its edits and deletions, into the same Discord message."""
        from .core_store import DISCORD_ORIGIN
        store = self.native.store
        loop = asyncio.get_running_loop()
        cursor, replaying_until = await self._feed_start(store)
        while True:
            try:
                events = await loop.run_in_executor(None, lambda: store.events_after(cursor))
                for at, kind, row in events:
                    cursor = at
                    if self.place is not None:
                        self.place.feed_cursor = at
                    if kind == "reaction":
                        # On any line that is also a Discord message, the ones
                        # that went out and the ones that came in.
                        target = self._mirrored.get(row["id"]) or self._discord_for_hub.get(row["id"])
                        if target is not None:
                            await self._mirror_reactions(row["id"], target)
                        continue
                    if row["origin"] == DISCORD_ORIGIN:
                        continue
                    if self.native.publish_channel and row["channel"] != self.native.publish_channel:
                        continue
                    if kind == "created" and not row["deleted"]:
                        label = self.native.servers.get(row["origin"], "")
                        if row["subject"].startswith("server:"):
                            # "Alice joined" from before the bridge came back is
                            # not late news, it is wrong news.
                            if at > replaying_until:
                                await self._system_to_discord(label, row["body"])
                            continue
                        who = row["name"] + (" [%s]" % label if label else "")
                        body = row["body"]
                        if row.get("reply_to"):
                            # A webhook cannot reply: a small line says what it
                            # answers, with a link to it when it is in Discord.
                            quoted = await loop.run_in_executor(None, lambda: store.quote_of(row["reply_to"]))
                            if quoted:
                                from . import discord_extras
                                body = discord_extras.reply_header(
                                    quoted[0], quoted[1], self._jump_url(row["reply_to"])) + "\n" + body
                        sent = await self._to_discord(who, body, face=row["name"])
                        if sent is not None:
                            self._mirrored[row["id"]] = sent
                            self._mirrored_back[sent] = row["id"]
                            while len(self._mirrored) > 2000:
                                old, gone = self._mirrored.popitem(last=False)
                                self._mirrored_back.pop(gone, None)
                                self._bot_reactions.pop(old, None)
                    elif kind in ("edited", "deleted") and row["id"] in self._mirrored:
                        await self._mirror_change(self._mirrored[row["id"]], None if kind == "deleted" else row["body"])
                        if kind == "deleted":
                            self._mirrored.pop(row["id"], None)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 - keep feeding
                self.last_error = "community feed: %s" % error
            await asyncio.sleep(1)

    async def _feed_start(self, store):
        """Where the feed starts: where it stopped, when that is worth it.

        Returns (cursor, replaying_until): events up to the second one are
        from while the bridge was away."""
        from .core_store import DISCORD_ORIGIN
        loop = asyncio.get_running_loop()
        latest = await loop.run_in_executor(None, store.last_event)
        if self.place is None:
            return latest, latest
        saved = self.place.feed_cursor
        if saved is None or saved > latest or not catchup.missed(self.place):
            # First start, a store that was replaced, or away for too long.
            self.place.feed_cursor = latest
            return latest, latest
        events = await loop.run_in_executor(None, lambda: store.events_after(saved, limit=5000))
        pending = [row for _, kind, row in events
                   if kind == "created" and not row["deleted"] and row["origin"] != DISCORD_ORIGIN
                   and not row["subject"].startswith("server:")
                   and (not self.native.publish_channel or row["channel"] == self.native.publish_channel)]
        what = catchup.plan(pending)
        if what == "none":
            return saved, latest
        if what == "replay":
            await self._notice("while the bridge was away, %d message%s in the game:"
                               % (len(pending), "" if len(pending) == 1 else "s"))
            return saved, latest
        lines, earlier = catchup.summary_lines(pending, self.native.servers)
        await self._notice("while the bridge was away, %d messages in the game" % len(pending),
                           "\n".join((["\u2026and %d earlier" % earlier] if earlier else []) + lines))
        self.place.feed_cursor = latest
        return latest, latest

    async def _notice(self, text, summary=None):
        """A line from the bot itself (not a player), with an optional summary under it."""
        if self.client is None:
            return
        try:
            import discord
            channel = self.client.get_channel(int(config.DISCORD_CHANNEL))
            if channel is None:
                return
            embed = discord.Embed(description=summary[:4096], color=0x269EFF) if summary else None
            await channel.send("*(%s)*" % text, **({"embed": embed} if embed else {}),
                               allowed_mentions=discord.AllowedMentions.none())
            self.sent_out += 1
        except Exception as error:      # noqa: BLE001
            self.last_error = "could not say what was missed: %s" % error

    async def _discord_catchup(self, first):
        """What was written in Discord while the bridge could not read it, into the game.

        Same rules as the other way: up to 15 go through as if just written,
        more get one line saying so, and nothing from more than 6 hours ago."""
        since = self.place.last_discord_id if self.place is not None else None
        if since is None or self.client is None:
            return
        if first and not catchup.missed(self.place):
            return
        try:
            import datetime
            import discord
            channel = self.client.get_channel(int(config.DISCORD_CHANNEL))
            if channel is None:
                return
            oldest = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=catchup.MAX_GAP)
            waiting = []
            async for message in channel.history(after=discord.Object(id=since), limit=200, oldest_first=True):
                self._read_up_to(message.id)
                if (message.author.bot or message.webhook_id or message.id in self._from_discord
                        or message.created_at < oldest or (message.content or "").startswith("!!")):
                    continue
                waiting.append(message)
            what = catchup.plan(waiting)
            if what == "replay":
                for message in waiting:
                    await self._to_game(message)
            elif what == "summary":
                text = "(%d messages in Discord while the bridge was away: read them there)" % len(waiting)
                if self.native is not None:
                    await asyncio.get_running_loop().run_in_executor(
                        None, lambda: self.native.from_discord(0, "Discord", text))
                else:
                    self.guardian.say("Discord", text)
        except Exception as error:      # noqa: BLE001 - catching up is a courtesy
            self.last_error = "could not catch up with Discord: %s" % error

    def _jump_url(self, hub_id):
        """A link to the Discord message a hub line is, or None when it is not one (any more)."""
        target = (getattr(self, "_mirrored", {}).get(hub_id)
                  or getattr(self, "_discord_for_hub", {}).get(hub_id))
        if target is None:
            return None
        channel, guild = self._guild()
        if target is None or channel is None or guild is None:
            return None
        return "https://discord.com/channels/%s/%s/%s" % (guild.id, channel.id, target)

    async def _mirror_change(self, sent, body):
        """Edit (or, with no body, delete) the Discord message a line became."""
        try:
            import discord
            from . import discord_text
            if self.webhook_url:
                webhook = discord.Webhook.from_url(self.webhook_url, client=self.client)
                if body is None:
                    await webhook.delete_message(sent)
                else:
                    _, guild = self._guild()
                    emojis = {e.name.lower(): (bool(e.animated), str(e.id)) for e in guild.emojis} if guild else {}
                    await webhook.edit_message(sent, content=discord_text.to_discord(
                        body, emojis=emojis, aliases=await self._aliases(), glyphs=glyph_names()))
            else:
                channel = self.client.get_channel(int(config.DISCORD_CHANNEL))
                message = await channel.fetch_message(sent)
                if body is None:
                    await message.delete()
                else:
                    await message.edit(content=message.content.split(": ", 1)[0] + ": " + body)
        except Exception as error:      # noqa: BLE001 - an old message may be gone
            self.last_error = "could not mirror an edit: %s" % error

    async def _change(self, author, discord_message, body):
        """Carry an edit or deletion made in Discord to the same line in the game."""
        hub_id = self._from_discord.get(discord_message)
        if hub_id is None:
            return
        try:
            row = await asyncio.get_running_loop().run_in_executor(
                None, lambda: self.native.store.revision_of(hub_id))
            if row is None:
                return
            who = author.id if author is not None else self._discord_author(hub_id)
            name = author.display_name if author is not None else "discord"
            await asyncio.get_running_loop().run_in_executor(
                None, lambda: self.native.change_from_discord(who, name, hub_id, body))
            if body is None:
                self._from_discord.pop(discord_message, None)
        except Exception as error:      # noqa: BLE001 - the old line stays
            self.last_error = "could not carry a Discord edit: %s" % error

    async def _mirror_reactions(self, hub_id, discord_message):
        """The bot's own reactions follow the game's: one per emoji anybody in
        the game is using on that line, the way MineWave's bot does it."""
        try:
            wanted = await asyncio.get_running_loop().run_in_executor(
                None, lambda: self.native.store.game_reactions(hub_id))
            have = self._bot_reactions.setdefault(hub_id, set())
            channel, guild = self._guild()
            if channel is None:
                return
            message = channel.get_partial_message(discord_message)
            for emoji in sorted(wanted - have):
                await message.add_reaction(self._discord_emoji(emoji, guild))
                have.add(emoji)
            for emoji in sorted(have - wanted):
                await message.remove_reaction(self._discord_emoji(emoji, guild), self.client.user)
                have.discard(emoji)
        except Exception as error:      # noqa: BLE001 - reactions are a courtesy
            self.last_error = "could not mirror a reaction: %s" % error

    @staticmethod
    def _discord_emoji(emoji, guild):
        """`:kekw:` is the community's emoji in Discord; anything else is itself.
        A glyph from the mod's picker is that emote, by name."""
        name = glyph_names().get(emoji)
        if name is not None:
            emoji = ":%s:" % name
        if guild is not None and emoji.startswith(":") and emoji.endswith(":"):
            for custom in guild.emojis:
                if custom.name.lower() == emoji[1:-1].lower():
                    return custom
        return emoji

    async def _reaction_from_discord(self, payload, active):
        if self.native is None or self.client is None or payload.user_id == getattr(self.client.user, "id", None):
            return
        hub_id = self._from_discord.get(payload.message_id) or self._mirrored_back.get(payload.message_id)
        if hub_id is None:
            return
        emoji = payload.emoji
        name = (":%s:" % emoji.name) if getattr(emoji, "id", None) else str(emoji)
        member = getattr(payload, "member", None)
        who = member.display_name if member is not None else "discord"
        try:
            await asyncio.get_running_loop().run_in_executor(
                None, lambda: self.native.react_from_discord(payload.user_id, who, hub_id, name, active))
        except Exception as error:      # noqa: BLE001 - a reaction is a courtesy
            self.last_error = "could not carry a Discord reaction: %s" % error

    def _discord_author(self, hub_id):
        """Who wrote a line that came from Discord (for a deletion, which says nobody)."""
        with self.native.store._db() as db:
            row = db.execute("SELECT subject FROM core_messages WHERE id=?", (hub_id,)).fetchone()
        return row["subject"].split(":", 1)[1] if row else ""

    async def _aliases(self):
        """`@name` -> Discord id for names only one person has; a minute old at most."""
        now = time.time()
        if now - self._alias_time < 60:
            return self._alias_map
        from . import discord_text
        from .discord_directory import mention_candidates
        channel, guild = self._guild()
        aliases = {}
        if guild is not None and channel is not None and self.links is not None:
            try:
                aliases = discord_text.unique_aliases(await mention_candidates(guild, channel, self.links))
            except Exception:           # noqa: BLE001 - no pings is the safe answer
                aliases = {}
        self._alias_map, self._alias_time = aliases, now
        return aliases

    async def _external_emoji(self, eid, animated):
        """An emoji from another Discord server, stored here so the mod can draw it."""
        if eid in self._emoji_files:
            return self._emoji_files[eid]
        stored = None
        try:
            import httpx
            from . import upload
            url = "https://cdn.discordapp.com/emojis/%s.%s?size=64" % (eid, "gif" if animated else "png")
            async with httpx.AsyncClient(timeout=15) as http:
                response = await http.get(url)
            if response.status_code == 200 and len(response.content) <= 2 * 1024 * 1024:
                result = upload.store(response.content)
                stored = result[0] if result else None
        except Exception as error:      # noqa: BLE001 - the name still reads
            self.last_error = "could not bring emoji %s: %s" % (eid, error)
        if len(self._emoji_files) > 400:
            self._emoji_files.clear()
        self._emoji_files[eid] = stored
        return stored

    async def _readable(self, message, text):
        """Emojis and mentions as a Minecraft player can read them."""
        from . import discord_text
        guild = message.guild
        own = {str(e.id) for e in getattr(guild, "emojis", ())}
        external = {}
        for animated, _, eid in discord_text.emoji_ids(text)[:8]:
            if eid not in own:
                external[eid] = await self._external_emoji(eid, animated)
        user_ids, role_ids, channel_ids = discord_text.mentioned(text)
        users = {str(u.id): u.display_name for u in getattr(message, "mentions", ()) or ()}
        if user_ids and self.links is not None:
            # Their Minecraft name when they linked: the mod pings by it.
            try:
                rows = await asyncio.get_running_loop().run_in_executor(
                    None, lambda: self.links.links(discord_ids=user_ids[:50]))
                users.update({row["discord_id"]: row["minecraft_name"] for row in rows})
            except Exception:           # noqa: BLE001 - Discord names still read
                pass
        roles, channels = {}, {}
        if guild is not None:
            for rid in role_ids:
                role = guild.get_role(int(rid))
                if role is not None:
                    roles[rid] = role.name
            for cid in channel_ids:
                found = guild.get_channel(int(cid))
                if found is not None:
                    channels[cid] = found.name
        return discord_text.to_game(text, own=own, external=external,
                                    users=users, roles=roles, channels=channels)

    async def _to_game(self, message):
        from . import discord_extras
        from .discord_directory import can_send_media
        if message.id in self._passed:
            return
        self._passed[message.id] = True
        while len(self._passed) > 2000:
            self._passed.popitem(last=False)
        who = message.author.display_name
        text = await self._readable(message, (message.content or "").strip())
        tokens, published = [], []
        # Pictures only from whoever Discord lets attach files here (or the
        # roles the community chose); everybody else's text still crosses,
        # and a file or picture that does not says that it was sent.
        if can_send_media(message.channel, message.author):
            for attachment in discord_extras.pictures(message)[:4]:
                token = await self._store(attachment)
                if token:
                    tokens.append(token)
                    published.append(attachment)
            # A spoiler picture travels covered, `[spoil:...]`, for the mod to
            # open with a click (5.1+). Only on a community: its server hands
            # players without the mod "[spoiler]", and an older mod does not
            # know the token, so it shows text and never the picture.
            if self.native is not None:
                for attachment in discord_extras.spoiler_pictures(message)[:4]:
                    token = await self._store(attachment)
                    if token and token.startswith("[img:"):
                        tokens.append("[spoil:" + token[len("[img:"):])
                        published.append(attachment)
            for attachment in discord_extras.videos(message)[:2]:
                token = await self._store_video(attachment)
                if token:
                    tokens.append(token)
                    published.append(attachment)
            for url in discord_extras.sticker_urls(message)[:2]:
                token = await self._store_url(url)
                if token:
                    tokens.append(token)
        body = discord_extras.compose(text, message, tokens, published, covered=self.native is not None)
        if not body:
            return
        # One line, whatever they wrote: a paste of forty lines would push the
        # whole game chat off the screen for everybody.
        body = body.replace("\n", " ")[:400]
        if self.native is not None:
            try:
                author = message.author
                from . import discord_avatars
                discord_avatars.remember(author.id, discord_avatars.url_of_user(author))
                reference = getattr(getattr(message, "reference", None), "message_id", None)
                answers = (self._from_discord.get(reference) or self._mirrored_back.get(reference)) if reference else None
                created = await asyncio.get_running_loop().run_in_executor(
                    None, lambda: self.native.from_discord(author.id, who, body, answers))
                if created:
                    self._from_discord[message.id] = created["id"]
                    self._discord_for_hub[created["id"]] = message.id
                    while len(self._from_discord) > 2000:
                        _, gone = self._from_discord.popitem(last=False)
                        self._discord_for_hub.pop(gone, None)
                self.sent_in += 1
            except Exception as error:  # noqa: BLE001 - say why, keep the bridge up
                self.last_error = "could not pass a Discord line to the community: %s" % error
            return
        if self.guardian.say(who, body):
            self.sent_in += 1

    async def _store(self, attachment):
        """Bring an image over and return the token the mod draws.

        Fetched and re-served rather than linked: Discord's own URLs are signed
        and expire, and the chat must never carry a URL a client would fetch
        blindly.
        """
        try:
            from . import upload
        except ImportError:
            return None
        if not (attachment.content_type or "").startswith("image/"):
            return None
        try:
            data = await attachment.read()
        except Exception:               # noqa: BLE001
            return None
        try:
            stored = upload.store(data)
        except Exception as error:      # noqa: BLE001
            self.last_error = "could not store %s: %s" % (attachment.filename, error)
            return None
        if not stored:
            return None
        name, width, height = stored
        return IMAGE_TOKEN % (name, width, height)


    async def _store_video(self, attachment):
        """A video as its first seconds, with its link right before the token
        so the mod knows what a click opens (and hides the link)."""
        try:
            from . import upload
        except ImportError:
            return None
        url = getattr(attachment, "url", "") or ""
        stored = await asyncio.get_running_loop().run_in_executor(None, lambda: upload.store_video(url))
        if not stored:
            return None
        name, width, height = stored
        return url + " " + IMAGE_TOKEN % (name, width, height)

    async def _store_url(self, url):
        """A sticker: fetched from Discord's CDN and stored like any picture."""
        try:
            import httpx
            from . import upload
            async with httpx.AsyncClient(timeout=15) as http:
                response = await http.get(url)
            if response.status_code != 200 or len(response.content) > 4 * 1024 * 1024:
                return None
            stored = await asyncio.get_running_loop().run_in_executor(None, lambda: upload.store(response.content))
        except Exception as error:      # noqa: BLE001 - the label still reads
            self.last_error = "could not bring a sticker: %s" % error
            return None
        if not stored:
            return None
        name, width, height = stored
        return IMAGE_TOKEN % (name, width, height)

    # --------------------------------------------- asked by the upload half
    #
    # What the old bot answered on its own HTTP port, found with `docker
    # inspect`. Here it is the same process, so it is a function call.

    def _link_replaced(self, link):
        """A new link took an older one away: tell the Discord account that
        lost it. Runs on whatever thread made the link."""
        from . import link_commands
        notices = link_commands.replaced_notices(link)
        if notices and self.client is not None and self.loop is not None:
            self.loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self._direct(notices)))

    async def _direct(self, notices):
        for discord_id, text in notices:
            try:
                user = self.client.get_user(int(discord_id)) or await self.client.fetch_user(int(discord_id))
                await user.send(text)
            except Exception as error:  # noqa: BLE001 - closed DMs are common, not a failure
                print("[wavechat] could not tell %s about a replaced link: %s" % (discord_id, error))

    def _guild(self):
        from .discord_directory import bridge_channel
        channel = bridge_channel(self.client) if self.client is not None else None
        return channel, (channel.guild if channel is not None else None)

    async def screenshot_channels(self, subject):
        from .discord_directory import linked_member, selectable_channels
        channel, guild = self._guild()
        if guild is None:
            return []
        member = await linked_member(guild, self.links, subject)
        return selectable_channels(guild, member, guild.me, channel.id)

    async def mentions(self):
        from .discord_directory import mention_candidates
        channel, guild = self._guild()
        if guild is None or self.links is None:
            return []
        return await mention_candidates(guild, channel, self.links)

    def private_destination(self, destination):
        """A channel chosen in the game that is not the bridge channel: what
        goes there is for that channel only, never the game or a hub URL."""
        bridge, _ = self._guild()
        return bool(destination) and bridge is not None and str(destination) != str(bridge.id)

    async def publish_attachment(self, name, subject, blob, ext, caption, destination):
        """A picture for one Discord channel, uploaded to Discord itself.

        Discord keeps it, under that channel's permissions; the hub never
        stores it, so leaving that channel means losing sight of it, which is
        what a private channel means. Checked again here: a list handed to the
        client a minute ago is not a permission.
        """
        import discord
        import io
        _, guild = self._guild()
        allowed = {row["id"] for row in await self.screenshot_channels(subject)}
        if str(destination) not in allowed:
            raise PermissionError("channel not allowed")
        from . import discord_text
        target = guild.get_channel(int(destination))
        filename = "screenshot." + ext
        # The caption reads like chat: emotes and `@name` as Discord has them.
        # An embed never pings, so a ping goes in the message itself, and only
        # for people: never everybody, never a role.
        if caption:
            emojis = {e.name.lower(): (bool(e.animated), str(e.id)) for e in getattr(guild, "emojis", ())}
            caption = discord_text.to_discord(caption, emojis=emojis, aliases=await self._aliases(),
                                              glyphs=glyph_names())
        pings = dict.fromkeys(discord_text.USER.findall(caption or ""))
        embed = discord.Embed(description=caption or None, color=0x269EFF)
        embed.set_author(name=name + " [game]", icon_url=FACE_URL % name)
        embed.set_image(url="attachment://" + filename)
        await target.send(content=" ".join("<@%s>" % uid for uid in pings) or None,
                          embed=embed, file=discord.File(io.BytesIO(blob), filename=filename),
                          allowed_mentions=discord.AllowedMentions(
                              everyone=False, roles=False, users=True, replied_user=False))

    async def publish_upload(self, name, subject, file, width, height, caption="", destination=""):
        """Put a picture sent from the game where the player chose.

        The bridge channel (or no choice) means the game and Discord. Any
        other channel goes through `publish_attachment` instead.
        """
        token = IMAGE_TOKEN % (file, width, height)
        url = config.PUBLIC_URL.rstrip("/") + "/v1/media/" + file
        bridge, guild = self._guild()
        if self.private_destination(destination):
            # The hub's upload route sends these as attachments; a picture
            # already stored here still must not go to a channel as a public URL.
            raise PermissionError("channel not allowed")
        if bridge is not None and guild is not None:
            # A linked player is a Discord member whose permissions somebody
            # may have taken away; that holds in the bridge channel too. An
            # unlinked player is posting to the game's own chat, which is what
            # every server did before accounts could be linked.
            from .discord_directory import linked_member
            member = await linked_member(guild, self.links, subject)
            if member is not None:
                rights = bridge.permissions_for(member)
                if not (rights.view_channel and rights.send_messages and rights.attach_files):
                    raise PermissionError("channel not allowed")
        if self.native is not None:
            # A community: every server and Discord, through the store, from
            # the server the player is on (Discord gets it from the feed).
            await asyncio.get_running_loop().run_in_executor(
                None, lambda: self.native.from_upload(subject, name, (caption + " " + token).strip()))
            return
        self.guardian.say(name, (caption + " " + token).strip())
        await self._to_discord(name, ((caption + "\n") if caption else "") + url)
