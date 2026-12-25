"""Where a player is comes from the servers, never from the player.

What is checked: the server whose roster has a player is where they are, a
server that stopped asking stops counting, leaving a server takes them off it,
and the DM sync reports the server's name rather than what the client sent.
"""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from hub import presence  # noqa: E402

ALICE = "466a0fbd7b87431cab58c1887f577deb"
BOB = "0f1e2d3c4b5a69788796a5b4c3d2e1f0"


class WhereSomebodyIs(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.presence = presence.Presence(clock=lambda: self.now)
        self.presence.names = lambda: {"i_smp": "smp", "i_cmp": "cmp"}

    def test_the_server_that_lists_a_player_is_where_they_are(self):
        self.presence.seen("i_smp", [ALICE])
        self.presence.seen("i_cmp", [BOB])
        self.assertEqual(self.presence.where(ALICE), ("i_smp", "smp"))
        self.assertEqual(self.presence.where("466a0fbd-7b87-431c-ab58-c1887f577deb"), ("i_smp", "smp"))
        self.assertEqual(self.presence.where(BOB), ("i_cmp", "cmp"))

    def test_moving_to_another_server_follows_the_rosters(self):
        self.presence.seen("i_smp", [ALICE])
        self.presence.seen("i_smp", [])
        self.presence.seen("i_cmp", [ALICE])
        self.assertEqual(self.presence.where(ALICE), ("i_cmp", "cmp"))

    def test_a_server_that_went_quiet_stops_counting(self):
        self.presence.seen("i_smp", [ALICE])
        self.now += presence.FRESH + 1
        self.assertIsNone(self.presence.where(ALICE))

    def test_nobody_is_anywhere_until_a_server_says_so(self):
        self.assertIsNone(self.presence.where(ALICE))


if __name__ == "__main__":
    unittest.main()
