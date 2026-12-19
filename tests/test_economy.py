import asyncio
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from lounge.storage import db
from lounge.services.economy import settle


class BalanceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(db, "DB_PATH", tmp + "/test.db"))
        await db.init_db(create=True, path=db.DB_PATH)
        await db.ensure_player(1, 2, "player")
        await db.add_chips(1, 2, 10)

    async def test_concurrent_losses(self):
        results = await asyncio.gather(*(settle(1, 2, 10, "abc", n) for n in range(3)),
                                       return_exceptions=True)
        self.assertEqual(sum(not isinstance(r, Exception) and r["balance_after"] == 0 for r in results), 1)
        self.assertEqual(sum(isinstance(r, ValueError) for r in results), 2)
        self.assertEqual((await db.get_player(1, 2))[-1], 0)

    async def test_bounds_and_funding_even_for_winners(self):
        for bet in (0, -1, 11, 1001):
            with self.assertRaises(ValueError):
                await settle(1, 2, bet, "aaa", 1)

    async def test_duplicate_rollback_and_migration(self):
        self.assertEqual((await settle(1, 2, 10, "aaa", 1))["balance_after"], 80)
        self.assertEqual((await settle(1, 2, 10, "abc", 1))["balance_after"], 80)
        await db.init_db(create=True, path=db.DB_PATH)
        self.assertEqual((await db.get_player(1, 2))[-1], 80)
        with sqlite3.connect(db.DB_PATH) as con:
            self.assertEqual(con.execute("SELECT amount,balance_after FROM transactions ORDER BY id").fetchall(),
                             [(10, 10), (70, 80)])

    async def test_team_record(self):
        await db.ensure_player(1, 3, "second")
        await db.record_game_result(game_id="team", guild_id=1, game_type="mafia_full",
                                    channel_id=1, host_id=2, players_json="[2,3]", winner_id=2,
                                    duration_sec=123, winning_side="mafia",
                                    rewards=[(2, True, 15), (3, True, 15)])
        with sqlite3.connect(db.DB_PATH) as con:
            self.assertEqual(con.execute("SELECT winning_side FROM games").fetchone(), ("mafia",))
            self.assertEqual(con.execute("SELECT user_id FROM transactions WHERE won=1 ORDER BY user_id").fetchall(),
                             [(2,), (3,)])
