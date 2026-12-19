import asyncio
import logging
import time

from lounge.storage import db

log = logging.getLogger(__name__)


class GameClock:
    def __init__(self):
        self.stopped = None
        self.offset = 0
        self.running = asyncio.Event()
        self.running.set()

    def now(self):
        return (self.stopped if self.stopped is not None else time.monotonic()) - self.offset

    def pause(self):
        if self.stopped is None:
            self.stopped = time.monotonic()
            self.running.clear()

    def resume(self):
        if self.stopped is not None:
            self.offset += time.monotonic() - self.stopped
            self.stopped = None
            self.running.set()

    async def until(self, deadline):
        while True:
            await self.running.wait()
            remaining = deadline - self.now()
            if remaining <= 0:
                return
            await asyncio.sleep(remaining)


clock = GameClock()


async def track(bot, game_id, kind, guild, channel, message=None):
    if getattr(bot, "track_sessions", False) is not True:
        return
    async with db.connection(write=True) as con:
        await con.execute("""INSERT INTO sessions(game_id,kind,guild_id,channel_id,message_id) VALUES(?,?,?,?,?)
            ON CONFLICT(game_id) DO UPDATE SET kind=excluded.kind, message_id=excluded.message_id""",
            (game_id, kind, guild, channel, message))


async def forget(bot, game_id):
    if getattr(bot, "track_sessions", False) is not True:
        return
    try:
        async with db.connection(write=True) as con:
            await con.execute("DELETE FROM sessions WHERE game_id=?", (game_id,))
    except Exception:
        log.exception("Не удалось закрыть запись стола %s", game_id)


async def interrupted():
    async with db.connection() as con:
        return await con.execute_fetchall("""SELECT s.*, g.winning_side, g.winner_id, g.id IS NOT NULL AS completed
            FROM sessions s LEFT JOIN games g USING(game_id)""")
