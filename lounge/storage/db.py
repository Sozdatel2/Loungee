import asyncio
import json
import os
from contextlib import asynccontextmanager, nullcontext
from weakref import WeakValueDictionary
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiosqlite

from .migrations import BUSY_SECONDS, DEFAULT_PATH, migrate, resolve_path

DB_PATH = os.getenv("LOUNGE_DB_PATH", str(DEFAULT_PATH))


async def init_db(*, create=False, path=None):
    if path is None:
        path = resolve_path(DB_PATH, create=create)
    else:
        path = Path(path)
    await asyncio.to_thread(migrate, path, create)


async def get_db():
    return await aiosqlite.connect(Path(DB_PATH).as_uri() + "?mode=rw", uri=True, timeout=BUSY_SECONDS)


_writers = WeakValueDictionary()


@asynccontextmanager
async def writer():
    # SQLite accepts one writer. Queue before spawning aiosqlite worker threads.
    lock = _writers.setdefault(asyncio.get_running_loop(), asyncio.Lock())
    async with asyncio.timeout(BUSY_SECONDS):
        await lock.acquire()
    try:
        yield
    finally:
        lock.release()


@asynccontextmanager
async def connection(*, write=False):
    async with writer() if write else nullcontext():
        async with _transaction(write) as db:
            yield db


@asynccontextmanager
async def _transaction(write):
    db = await get_db()
    try:
        db.row_factory = aiosqlite.Row
        if write:
            await db.execute("BEGIN IMMEDIATE")
        yield db
        if write:
            await db.commit()
    except BaseException:
        if write:
            await db.rollback()
        raise
    finally:
        await db.close()


async def one(db, sql, *params):
    async with db.execute(sql, params) as cursor:
        return await cursor.fetchone()


async def get_player(guild_id, user_id):
    async with connection() as db:
        row = await one(db, """SELECT username,games_played,games_won,chips
            FROM players WHERE guild_id=? AND user_id=?""", guild_id, user_id)
        return tuple(row) if row else None


REGISTER = """INSERT INTO players(guild_id,user_id,username) VALUES(?,?,?)
    ON CONFLICT(guild_id,user_id) DO UPDATE SET username=excluded.username"""


async def ensure_players(guild_id, players):
    async with connection(write=True) as db:
        await db.executemany(REGISTER, [(guild_id, uid, name) for uid, name in players])


async def ensure_player(guild_id, user_id, username):
    await ensure_players(guild_id, [(user_id, username)])


async def get_top_players(guild_id, limit=10):
    async with connection() as db:
        return await db.execute_fetchall("""SELECT user_id,username,chips,games_played,games_won
            FROM players WHERE guild_id=? ORDER BY chips DESC,user_id LIMIT ?""", (guild_id, limit))


async def grant_xp(db, guild, player, amount):
    await db.execute("""INSERT INTO progress(guild_id,user_id,xp) VALUES(?,?,?)
        ON CONFLICT(guild_id,user_id) DO UPDATE SET xp=xp+excluded.xp""", (guild, player, amount))


async def record_game_result(
    *, game_id: str, guild_id: int, game_type: str, channel_id: int,
    host_id: int, players_json: str, winner_id: int | None, duration_sec: int,
    rewards: list[tuple[int, bool, int]], winning_side: str | None = None,
    started_at: float | None = None,
) -> bool:
    """Commit history and every award once; return False for an already saved game."""
    if not game_id or not rewards or len({uid for uid, _, _ in rewards}) != len(rewards):
        raise ValueError("A game needs a unique ID and distinct reward recipients")
    async with connection(write=True) as db:
        cursor = await db.execute(
            """INSERT INTO games
                (game_id, guild_id, game_type, channel_id, host_id, players,
                 winner_id, duration_sec, finished_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
               ON CONFLICT(game_id) DO NOTHING""",
            (game_id, guild_id, game_type, channel_id, host_id, players_json,
             winner_id, duration_sec),
        )
        if cursor.rowcount == 0:
            return False
        await db.execute("""UPDATE games SET winning_side=?,
            started_at=COALESCE(datetime(?, 'unixepoch'), datetime(finished_at, ?))
            WHERE game_id=?""", (winning_side, started_at, f"-{duration_sec} seconds", game_id))
        for user_id, won, chips_delta in rewards:
            cursor = await db.execute(
                """UPDATE players SET games_played = games_played + 1,
                   games_won = games_won + ?, chips = chips + ?
                   WHERE guild_id = ? AND user_id = ?""",
                (int(won), chips_delta, guild_id, user_id),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"Missing player {user_id} in guild {guild_id}")
            await grant_xp(db, guild_id, user_id, 50 if won else 20)
            await log_delta(db, guild_id, user_id, chips_delta, game_type, game_id, won)
        return True


async def log_delta(db, guild_id, user_id, amount, reason, game_id=None, won=None):
    await db.execute("""INSERT INTO transactions
        (guild_id,user_id,amount,balance_after,reason,game_id,won)
        SELECT guild_id,user_id,?,chips,?,?,? FROM players WHERE guild_id=? AND user_id=?""",
        (amount, reason, game_id, won, guild_id, user_id))


async def change_balance(guild_id, user_id, amount, *, required=0, reason="adjustment", game_id=None):
    async with connection(write=True) as db:
        async with db.execute("""UPDATE players SET chips=chips+?
                WHERE guild_id=? AND user_id=? AND chips>=? RETURNING chips""",
                (amount, guild_id, user_id, max(required, -amount))) as cursor:
            row = await cursor.fetchone()
        if row is None:
            raise ValueError("Проверьте профиль и баланс, сэр. Для ставки нужно достаточно фишек.")
        await log_delta(db, guild_id, user_id, amount, reason, game_id)
        return row[0]


async def add_chips(guild_id: int, user_id: int, amount: int) -> bool:
    await change_balance(guild_id, user_id, amount)
    return True


DAILY = (10, 15, 20, 25, 30, 40, 60)


async def claim_daily(guild, player, username, *, now=None):
    async with connection(write=True) as db:
        today = (now or datetime.now(UTC)).astimezone(UTC).date()
        row = await one(db, "SELECT claimed_on,streak FROM progress WHERE guild_id=? AND user_id=?", guild, player)
        if row and row["claimed_on"] and row["claimed_on"] >= today.isoformat():
            return 0, row["streak"]
        yesterday = (today - timedelta(days=1)).isoformat()
        day = row["streak"] % 7 + 1 if row and row["claimed_on"] == yesterday else 1
        amount = DAILY[day - 1]
        await db.execute(REGISTER, (guild, player, username))
        await grant_xp(db, guild, player, 5)
        await db.execute("UPDATE progress SET claimed_on=?,streak=? WHERE guild_id=? AND user_id=?",
                         (today.isoformat(), day, guild, player))
        await db.execute("UPDATE players SET chips=chips+? WHERE guild_id=? AND user_id=?", (amount, guild, player))
        await log_delta(db, guild, player, amount, "daily", f"daily:{today}")
        return amount, day


async def profile(guild, player):
    async with connection() as db:
        return await one(db, """WITH target(guild_id,user_id) AS (VALUES(?,?))
            SELECT COALESCE(p.chips,0) chips, COALESCE(games_played,0) games_played,
            COALESCE(games_won,0) games_won, COALESCE(xp,0) xp, claimed_on, streak,
            CASE WHEN p.user_id IS NULL THEN '—' ELSE
            (SELECT COUNT(*)+1 FROM players WHERE guild_id=p.guild_id
             AND (chips>p.chips OR (chips=p.chips AND user_id<p.user_id))) END rank,
            (SELECT COUNT(*) FROM duels WHERE guild_id=t.guild_id AND user_id=t.user_id) duels,
            (SELECT COUNT(*) FROM duels WHERE guild_id=t.guild_id AND user_id=t.user_id AND outcome='win') wins
            FROM target t LEFT JOIN players p USING(guild_id,user_id) LEFT JOIN progress USING(guild_id,user_id)""", guild, player)


async def history(guild, player, offset, limit):
    async with connection() as db:
        return await db.execute_fetchall("""SELECT * FROM transactions WHERE guild_id=? AND user_id=?
            ORDER BY id DESC LIMIT ? OFFSET ?""", (guild, player, limit, offset))


async def slot_receipt(guild, player):
    async with connection() as db:
        return await one(db, """SELECT * FROM receipts WHERE guild_id=? AND user_id=?
            ORDER BY rowid DESC LIMIT 1""", guild, player)


async def settle_slot(guild, player, event, bet, reels, multiplier):
    async with connection(write=True) as db:
        receipt = await one(db, "SELECT * FROM receipts WHERE event_id=?", event)
        if receipt:
            if (guild, player) != (receipt["guild_id"], receipt["user_id"]):
                raise ValueError("Чек недоступен.")
            return receipt
        delta = bet * (multiplier - 1)
        result = await one(db, """UPDATE players SET chips=chips+? WHERE guild_id=? AND user_id=?
            AND chips>=? RETURNING chips""", delta, guild, player, bet)
        if not result:
            raise ValueError("Недостаточно фишек. Загляните в /daily, сэр.")
        await log_delta(db, guild, player, delta, "slots", event)
        return await one(db, """INSERT INTO receipts(event_id,guild_id,user_id,bet,reels,multiplier,balance_after)
            VALUES(?,?,?,?,?,?,?) RETURNING *""", event, guild, player, bet, json.dumps(list(reels)), multiplier, result[0])


async def record_duel(game_id, guild, channel, players, scores, winner, reason, started_at):
    async with connection(write=True) as db:
        result = await db.execute("""INSERT INTO games(game_id,guild_id,game_type,channel_id,host_id,
            players,winner_id,duration_sec,started_at,finished_at)
            VALUES(?,?,'deck',?,?,?,?,MAX(0,unixepoch()-CAST(? AS INTEGER)),datetime(?,'unixepoch'),CURRENT_TIMESTAMP)
            ON CONFLICT(game_id) DO NOTHING""",
            (game_id, guild, channel, players[0], json.dumps(players), winner, started_at, started_at))
        if not result.rowcount:
            return False
        for uid, score in zip(players, scores, strict=True):
            outcome = "draw" if winner is None else "win" if uid == winner else "loss"
            await db.execute("INSERT INTO duels VALUES(?,?,?,?,?,?)", (game_id, guild, uid, score, outcome, reason))
        return True
