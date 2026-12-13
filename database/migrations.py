async def migrate(db, columns):
    if "winning_side" not in columns:
        await db.execute("ALTER TABLE games ADD COLUMN winning_side TEXT")
    await db.execute("""CREATE TABLE IF NOT EXISTS transactions (
        id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        amount INTEGER NOT NULL, balance_after INTEGER NOT NULL, reason TEXT NOT NULL,
        game_id TEXT, won INTEGER, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(game_id, guild_id, user_id))""")
    await db.execute("""CREATE TRIGGER IF NOT EXISTS prevent_overdraft
        BEFORE UPDATE OF chips ON players WHEN NEW.chips < 0 AND NEW.chips < OLD.chips
        BEGIN SELECT RAISE(ABORT, 'Insufficient chips'); END""")
