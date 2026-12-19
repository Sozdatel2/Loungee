import itertools
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from lounge.discord.commands.casino import Casino
from lounge.games.slots import SYMBOLS, payout


class SlotTests(unittest.IsolatedAsyncioTestCase):
    def test_exact_return(self):
        outcomes = [payout(r) for r in itertools.product(SYMBOLS, repeat=3)]
        self.assertEqual(len(outcomes), 125)
        self.assertEqual(sum(outcomes), 120)
        self.assertEqual(payout("aba"), 0)
        self.assertEqual(payout("abb"), 2)
        self.assertEqual(payout("aaa"), 8)

    async def test_repeat_owner_and_cooldown(self):
        casino = Casino(None)
        i = NS(guild_id=1, id=22, user=NS(id=2), response=AsyncMock(), followup=AsyncMock())
        with patch("lounge.discord.commands.casino.settle", return_value=dict(bet=10, balance_after=15, reels='["a","b","b"]', multiplier=2)) as settle:
            await casino.spin(i, 10)
            button = i.followup.send.call_args.kwargs["view"].children[0]
            await button.callback(i)
            i.user.id = 3
            await button.callback(i)
            settle.assert_awaited_once()
            self.assertEqual(i.response.send_message.await_count, 2)
