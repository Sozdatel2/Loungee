import asyncio
import hashlib
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime, UTC, timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch, AsyncMock

from lounge import app
from lounge.storage import db, migrations
from lounge.services.economy import level_info, settle
from lounge.services.sessions import interrupted, track


class ClubTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "club.db"
        self.enterContext(patch.object(db, "DB_PATH", self.path))
        await db.init_db(create=True, path=db.DB_PATH)

    async def test_daily_concurrent_and_per_guild(self):
        now = datetime(2026, 12, 31, 23, 59, tzinfo=UTC)
        requests = [db.claim_daily(1, 2, "player", now=now) for _ in range(8)]
        results = await asyncio.gather(*requests)
        self.assertEqual(results.count((10, 1)), 1)
        self.assertEqual(results.count((0, 1)), 7)
        self.assertEqual(await db.claim_daily(2, 2, "player", now=now), (10, 1))
        self.assertEqual(await db.claim_daily(1, 2, "player", now=now + timedelta(minutes=1)), (15, 2))
        profile = await db.profile(1, 2)
        self.assertEqual((profile["xp"], profile["chips"]), (10, 25))
        self.assertEqual((await db.profile(2, 2))["xp"], 5)
        self.assertEqual([r["amount"] for r in await db.history(1, 2, 0, 9)], [15, 10])

    async def test_cycle_and_gap(self):
        for i, amount in enumerate((10, 15, 20, 25, 30, 40, 60, 10, 15)):
            now = datetime(2026, 10, i+1, tzinfo=UTC)
            self.assertEqual(await db.claim_daily(7, 9, "guest", now=now), (amount, i % 7 + 1))
        self.assertEqual(await db.claim_daily(7, 9, "guest", now=now + timedelta(days=2)), (10, 1))
        self.assertEqual(level_info(399), (4, "Гость", 99))
        self.assertEqual(level_info(400), (5, "Завсегдатай", 0))
        self.assertEqual(level_info(5000), (51, "Легенда Lounge", 0))

    async def test_slot_replay_after_restart_at_zero(self):
        await db.claim_daily(7, 9, "guest")
        original = await settle(7, 9, 10, "abc", 55)
        self.assertEqual(original["balance_after"], 0)
        await db.init_db(path=db.DB_PATH)
        replay = await settle(7, 9, 10, "aaa", 55)
        self.assertEqual(dict(replay), dict(original))
        self.assertEqual(dict(await db.slot_receipt(7, 9)), dict(original))
        self.assertIsNone(await db.slot_receipt(1, 9))
        self.assertEqual(len(await db.history(7, 9, 0, 5)), 2)
        with self.assertRaises(ValueError):
            await settle(1, 9, 10, "aaa", 55)

    async def test_read_only_profile_and_duel_do_not_change_top(self):
        self.assertEqual((await db.profile(1, 4))["duels"], 0)
        args = ("duel", 1, 2, (4, 5), (10, 5), 4, "score", time.time())
        self.assertTrue(await db.record_duel(*args))
        self.assertFalse(await db.record_duel(*args))
        self.assertEqual(await db.get_top_players(1), [])
        self.assertEqual((await db.profile(1, 4))["wins"], 1)
        self.assertEqual((await db.profile(1, 5))["wins"], 0)
        self.assertEqual((await db.profile(1, 5))["duels"], 1)
        self.assertEqual((await db.profile(1, 5))["xp"], 0)
        self.assertEqual((await db.profile(2, 4))["duels"], 0)
        self.assertEqual(await db.history(1, 4, 0, 10), [])

    async def test_awards_rank_and_time(self):
        await db.ensure_players(1, [(uid, "same") for uid in range(15, 0, -1)])
        args = dict(game_id="test", guild_id=1, game_type="mafia_full", channel_id=2,
                    host_id=1, players_json="[1,2,3]", winner_id=2, duration_sec=600,
                    rewards=[(1, False, 3), (2, True, 15), (3, True, 15)])
        await asyncio.gather(db.record_game_result(**args), db.record_game_result(**args))
        self.assertEqual((await db.profile(1, 1))["xp"], 20)
        self.assertEqual((await db.profile(1, 2))["xp"], 50)
        self.assertEqual((await db.profile(1, 3))["rank"], 2)
        self.assertEqual([r[0] for r in await db.get_top_players(1, 3)], [2, 3, 1])
        async with db.connection() as con:
            row = await db.one(con, "SELECT unixepoch(finished_at)-unixepoch(started_at) FROM games")
            self.assertEqual(row[0], 600)
            plan = await con.execute_fetchall("EXPLAIN QUERY PLAN SELECT * FROM players WHERE guild_id=1 ORDER BY chips DESC,user_id LIMIT 10")
            self.assertIn("ranking", str([tuple(r) for r in plan]))

    async def test_interrupted_and_completed_sessions(self):
        message = NS(edit=AsyncMock())
        channel = NS(guild=NS(id=1), get_partial_message=lambda mid: message)
        bot = NS(track_sessions=True, get_channel=lambda cid: channel)
        await track(bot, "open", "lobby", 1, 2, 3)
        await track(bot, "open", "mafia", 1, 2, 4)
        await track(bot, "closed", "deck", 1, 2, 5)
        await db.record_duel("closed", 1, 2, (4, 5), (10, 5), 4, "score", time.time())
        self.assertEqual(len(await interrupted()), 2)
        with patch.object(app, "bot", bot), patch.object(app, "_recovered", False):
            await app.recover()
            await app.recover()
        self.assertEqual(message.edit.await_count, 2)
        self.assertIn("Победил", str(message.edit.await_args_list))
        self.assertIn("прервана", str(message.edit.await_args_list))
        self.assertEqual(await interrupted(), [])
        self.assertEqual((await db.profile(1, 4))["duels"], 1)

    async def test_upgrade_negative_balance_and_verified_backup(self):
        path = self.root / "legacy.db"
        with closing(sqlite3.connect(path)) as con, con:
            for statement in migrations.BASE.values():
                con.execute(statement)
            con.execute("INSERT INTO players(guild_id,user_id,chips) VALUES(1,2,-30)")
            con.execute("INSERT INTO games(guild_id,game_type) VALUES(1,'old')")
        with patch.object(db, "DB_PATH", path):
            await db.init_db(path=db.DB_PATH)
            await db.init_db(path=db.DB_PATH)
            await db.claim_daily(1, 2, "player")
            self.assertEqual((await db.get_player(1, 2))[-1], -20)
            with self.assertRaises(sqlite3.IntegrityError):
                async with db.connection(write=True) as con:
                    await con.execute("UPDATE players SET chips=-21")
        (backup,) = self.root.glob("backup-*")
        report = json.loads((backup / "verification.json").read_text())
        self.assertEqual(report["negative_balances"], 1)
        copy = backup / "lounge.db"
        self.assertEqual(report["sha256"], hashlib.sha256(copy.read_bytes()).hexdigest())
        with closing(sqlite3.connect(copy)) as con:
            self.assertEqual(con.execute("SELECT chips FROM players").fetchone()[0], -30)

    async def test_refuse_newer_and_missing_database(self):
        with (patch.object(migrations, "DEFAULT_PATH", self.root / "absent.db"),
              patch.object(Path, "cwd", return_value=self.root)):
            with self.assertRaises(FileNotFoundError):
                migrations.resolve_path(None, create=False)
        with closing(sqlite3.connect(self.path)) as con:
            con.execute("PRAGMA user_version=999")
        with self.assertRaises(RuntimeError):
            await db.init_db(path=db.DB_PATH)
        with self.assertRaises(ValueError):
            migrations.resolve_path("relative.db", create=True)
        with patch.object(migrations, "DEFAULT_PATH", self.path):
            with self.assertRaises(RuntimeError):
                migrations.resolve_path(self.root / "other.db", create=True)

    async def test_mafia_session_records_real_result(self):
        from lounge.discord.commands.mafia import Mafia
        from test_mafia import interaction
        bot = NS(track_sessions=True)
        cog = Mafia(bot)
        self.addCleanup(cog.cog_unload)
        i = interaction(1)
        members = {uid: NS(display_name="Гость", send=AsyncMock()) for uid in range(1, 5)}
        i.guild = NS(id=1, name="club", get_member=members.get)
        i.channel_id = 2
        i.channel = NS(guild=i.guild, send=AsyncMock(return_value=NS(id=55)))
        i.message.id = 54
        await track(bot, "shared", "lobby", 1, 2, 54)
        await cog.start_game(i, "lite", list(members), game_id="shared")
        g = cog.games[2]
        self.assertEqual(len(await interrupted()), 1)
        self.assertEqual((await interrupted())[0]["message_id"], 55)
        self.assertEqual(len({g.short_name(uid) for uid in members}), 4)
        self.assertEqual(sum(m.send.await_count for m in members.values()), 5)
        mafia = g.mafia_ids()[0]
        await cog.resolve_night(g)
        await cog.start_vote(g)
        for uid in members:
            g.register_vote(uid, mafia, 1)
        await cog.resolve_vote(g)
        self.assertFalse(cog.games)
        self.assertFalse(await interrupted())
        for uid in members:
            row = await db.profile(1, uid)
            self.assertEqual(row["xp"], 20 if uid == mafia else 50)
            self.assertEqual(row["chips"], 3 if uid == mafia else 15)

    async def test_fifty_writes(self):
        claims = [db.claim_daily(1, uid, "guest") for uid in range(1, 51)]
        self.assertEqual(await asyncio.gather(*claims), [(10, 1)] * 50)
        self.assertEqual(len(await db.get_top_players(1, 50)), 50)

    async def test_duel_result_and_receipt_visibility(self):
        from lounge.discord.commands.deck_of_fates import DeckOfFates
        from lounge.discord.commands.general import Lobby
        from test_deck_of_fates import request
        cog = DeckOfFates(NS(track_sessions=True))
        self.addCleanup(cog.cog_unload)
        await cog.invite(request(1), 2)
        table = cog.games[1, 1]
        await cog.action(table.view, request(2), "accept")
        for _ in range(10):
            uid = table.turn
            card = table.state.hand(uid)[0]
            await cog.action(table.view, request(uid), "play", card.id, "present")
        self.assertEqual((await db.profile(1, 1))["duels"], 1)
        self.assertFalse(await interrupted())
        i = request(1)
        i.guild = NS(name="club")
        i.user.display_name = "guest"
        i.user.display_avatar = NS(url="https://example.com/avatar.png")
        await Lobby.profile.callback(Lobby(None), i, None)
        view = i.followup.send.call_args.kwargs["view"]
        self.assertFalse(await view.interaction_check(request(2)))
        target = NS(id=2, display_name="guest", display_avatar=i.user.display_avatar)
        await Lobby.profile.callback(Lobby(None), i, target)
        self.assertNotIn("view", i.followup.send.call_args.kwargs)
