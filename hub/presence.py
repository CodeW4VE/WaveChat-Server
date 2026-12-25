"""Where each player is, as the community's servers say it, never the player.

Every paired server asks the hub for its deliveries about once a second and
sends the exact list of who is connected to it, checked against W4VE. That
list is the truth about presence: a player is on `cmp` because cmp says so.
A client can still say it is online (it is syncing its DMs from somewhere),
but not where.
"""
import re
import threading
import time

# A server that stopped asking has stopped telling; past this its players are
# no longer counted as on it.
FRESH = 10.0

# The board: what each server's W4VE says is on it, with names and which of
# them are bots, for things that show people a list (joinboard, a "who is
# online"). Sent on every join and leave and on a heartbeat, so a server that
# said nothing for this long is shown as unknown rather than as empty.
BOARD_FRESH = 90.0
BOARD_LIMIT = 100
_UUID = re.compile(r"[0-9a-f]{32}")
# Java names, plus what Bedrock bridges and offline servers put in front.
_NAME = re.compile(r"[A-Za-z0-9_.*-]{1,32}")


def board_entries(players):
    """A server's complete list for the board, checked. ValueError if not."""
    if not isinstance(players, list) or len(players) > BOARD_LIMIT:
        raise ValueError("invalid board roster")
    entries, seen = [], set()
    for player in players:
        if not isinstance(player, dict) or set(player) != {"uuid", "name", "bot"}:
            raise ValueError("invalid board player")
        # The uuid may be unknown (""): Carpet's bots never print one.
        uuid = str(player["uuid"]).replace("-", "").lower()
        if (not isinstance(player["name"], str) or not _NAME.fullmatch(player["name"])
                or (uuid and not _UUID.fullmatch(uuid)) or type(player["bot"]) is not bool
                or player["name"].lower() in seen or (uuid and uuid in seen)):
            raise ValueError("invalid board player")
        seen.update({player["name"].lower(), uuid} - {""})
        entries.append({"uuid": uuid, "name": player["name"], "bot": player["bot"]})
    return entries


class Presence:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.Lock()
        self.rosters = {}           # instance -> (seen_at, frozenset of uuids)
        self.boards = {}            # instance -> (reported_at, list of board entries)
        self.names = lambda: {}     # instance -> name players use, set by the hub

    def seen(self, instance, players):
        """A server's complete list of who is connected to it, right now."""
        roster = frozenset(str(player).replace("-", "").lower() for player in players)
        with self.lock:
            self.rosters[instance] = (self.clock(), roster)

    def report(self, instance, players):
        """A server's W4VE telling who is on it, names and bots included."""
        entries = board_entries(players)
        with self.lock:
            self.boards[instance] = (self.clock(), entries)

    def board(self, instance):
        """What that server reported, or None if it has not said lately."""
        with self.lock:
            found = self.boards.get(instance)
        if found is None or self.clock() - found[0] > BOARD_FRESH:
            return None
        return [dict(entry) for entry in found[1]]

    def where(self, uuid):
        """(instance, name) of the server this player is on, or None."""
        now = self.clock()
        uuid = str(uuid).replace("-", "").lower()
        with self.lock:
            found = [instance for instance, (at, roster) in self.rosters.items()
                     if now - at <= FRESH and uuid in roster]
        if not found:
            return None
        instance = sorted(found)[0]
        return instance, self.names().get(instance, instance)


# Set by the native chat when it starts; read by the DM service. None means
# this hub has no paired servers, and presence stays what the client says.
CURRENT = None
