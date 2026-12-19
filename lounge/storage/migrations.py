"""Transactional SQLite upgrades. No network access or Discord objects here."""

import hashlib
import json
import sqlite3
import tempfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

SCHEMA_VERSION = 1
BUSY_SECONDS = 2
DEFAULT_PATH = Path(__file__).resolve().parents[2] / "data" / "lounge.db"


def resolve_path(configured: str | Path | None, *, create: bool) -> Path:
    target = Path(configured) if configured is not None else DEFAULT_PATH
    if not target.is_absolute():
        raise ValueError("LOUNGE_DB_PATH должен быть абсолютным")
    target = target.resolve()
    old_paths = (DEFAULT_PATH, Path.cwd() / "data" / "lounge.db")
    for path in old_paths:
        if path.exists() and (not target.exists() or not path.samefile(target)):
            raise RuntimeError("Обнаружена другая база Lounge. Сверьте рабочий каталог и LOUNGE_DB_PATH.")
    if not target.exists() and not create:
        raise FileNotFoundError("Рабочая база Lounge отсутствует. Проверьте путь или создайте базу явно.")
    return target


def _check_integrity(db: sqlite3.Connection) -> None:
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise RuntimeError("SQLite обнаружила повреждение базы Lounge")
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise RuntimeError("Нарушена целостность ссылок в базе Lounge")


def _digest(db: sqlite3.Connection, columns: dict[str, list[str]]) -> dict:
    """Compare every original field, even when upgrading pre-game_id databases."""
    report = {}
    for table, names in columns.items():
        guild_index = names.index("guild_id")
        order = "guild_id,user_id" if table == "players" else "id"
        query = f"SELECT {','.join(names)} FROM {table} ORDER BY {order}"
        groups = {}
        for row in db.execute(query):
            key = str(row[guild_index])
            if key not in groups:
                groups[key] = [0, hashlib.sha256()]
            groups[key][0] += 1
            groups[key][1].update(json.dumps(row).encode("utf-8") + b"\n")
        report[table] = {guild: {"rows": count, "sha256": digest.hexdigest()}
                         for guild, (count, digest) in groups.items()}
    return report


def _backup(path: Path, columns: dict[str, list[str]]) -> dict:
    # The caller holds BEGIN IMMEDIATE. Use an independent reader for backup().
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    folder = Path(tempfile.mkdtemp(prefix=f"backup-{stamp}-", dir=path.parent))
    backup = folder / "lounge.db"
    backup.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=BUSY_SECONDS)) as source:
        with closing(sqlite3.connect(backup)) as target:
            source.backup(target)
    with closing(sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True)) as check:
        _check_integrity(check)
        original = _digest(check, columns)
        negative = check.execute("SELECT COUNT(*) FROM players WHERE chips < 0").fetchone()[0]
    with backup.open("rb") as stream:
        checksum = hashlib.file_digest(stream, "sha256").hexdigest()
    report = {"sha256": checksum, "tables": original, "negative_balances": negative}
    manifest = folder / "verification.json"
    manifest.touch(mode=0o600, exist_ok=False)
    manifest.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return original


# The first three tables retain the 0.1.4 column order and INSERT defaults.
BASE = {
    "players": """CREATE TABLE players (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, username TEXT,
        games_played INTEGER DEFAULT 0, games_won INTEGER DEFAULT 0, chips INTEGER DEFAULT 0,
        first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (guild_id, user_id))""",
    "games": """CREATE TABLE games (
        id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, game_type TEXT NOT NULL,
        channel_id INTEGER, host_id INTEGER, players TEXT, winner_id INTEGER, duration_sec INTEGER,
        started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, finished_at TIMESTAMP,
        game_id TEXT, winning_side TEXT)""",
    "transactions": """CREATE TABLE transactions (
        id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        amount INTEGER NOT NULL, balance_after INTEGER NOT NULL, reason TEXT NOT NULL,
        game_id TEXT, won INTEGER, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(game_id, guild_id, user_id))""",
}
OVERDRAFT = """CREATE TRIGGER IF NOT EXISTS prevent_overdraft
    BEFORE UPDATE OF chips ON players WHEN NEW.chips < 0 AND NEW.chips < OLD.chips
    BEGIN SELECT RAISE(ABORT, 'Insufficient chips'); END"""

ADDITIONS = (
    """CREATE TABLE IF NOT EXISTS progress (
        guild_id INTEGER, user_id INTEGER, xp INTEGER NOT NULL DEFAULT 0,
        claimed_on TEXT, streak INTEGER DEFAULT 0, PRIMARY KEY(guild_id,user_id))""",
    """CREATE TABLE IF NOT EXISTS duels (
        game_id TEXT, guild_id INTEGER, user_id INTEGER, score INTEGER,
        outcome TEXT, reason TEXT, PRIMARY KEY(game_id,user_id))""",
    """CREATE TABLE IF NOT EXISTS receipts (
        event_id TEXT PRIMARY KEY, guild_id INTEGER, user_id INTEGER, bet INTEGER,
        reels TEXT, multiplier INTEGER, balance_after INTEGER, created_at TEXT DEFAULT CURRENT_TIMESTAMP)""",
    """CREATE TABLE IF NOT EXISTS sessions (
        game_id TEXT PRIMARY KEY, kind TEXT, guild_id INTEGER, channel_id INTEGER, message_id INTEGER, opened_at INTEGER DEFAULT (unixepoch()))""",
    "CREATE INDEX IF NOT EXISTS ranking ON players(guild_id, chips DESC, user_id)",
    "CREATE INDEX IF NOT EXISTS history ON transactions(guild_id,user_id,id DESC)",
    "CREATE INDEX IF NOT EXISTS personal_duels ON duels(guild_id,user_id)",
    "CREATE INDEX IF NOT EXISTS spins ON receipts(guild_id,user_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS games_game_id ON games(game_id)",
)


def migrate(path: Path, create: bool) -> None:
    if sqlite3.sqlite_version_info < (3, 38, 0):
        raise RuntimeError("Для Lounge нужна SQLite 3.38 или новее")
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    mode = "rwc" if create else "rw"
    with closing(sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=BUSY_SECONDS)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError("Эта база создана более новой версией Lounge")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not tables and not create:
            raise RuntimeError("Пустая база. Для новой установки используйте --init-db")
        if tables and not {"players", "games"} <= tables:
            raise RuntimeError("Неизвестная структура базы Lounge")
        columns = {t: [row[1] for row in db.execute(f"PRAGMA table_info({t})")] for t in BASE if t in tables}
        if version and not {"progress", "duels", "receipts", "sessions", "transactions"} <= tables:
            raise RuntimeError("Неполная схема Lounge")
        with closing(sqlite3.connect(":memory:")) as check:
            for statement in (*BASE.values(), *ADDITIONS):
                check.execute(statement)
            for table in (*BASE, "progress", "duels", "receipts", "sessions"):
                if table not in tables:
                    continue
                expected = {r[1] for r in check.execute(f"PRAGMA table_info({table})")}
                actual = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
                optional = {"game_id", "winning_side"} if table == "games" else set()
                if not expected - optional <= actual <= expected:
                    raise RuntimeError(f"Несовместимая таблица {table}")
        missing = {"game_id", "winning_side"} - set(columns.get("games", []))
        upgrading = bool(tables) and (version < SCHEMA_VERSION or missing)
        if upgrading:
            _check_integrity(db)
            original = _backup(path, columns)
        for table, sql in BASE.items():
            if table not in tables:
                db.execute(sql)
        if "games" in tables:
            for field in sorted(missing):
                db.execute(f"ALTER TABLE games ADD COLUMN {field} TEXT")
        for statement in ADDITIONS:
            db.execute(statement)
        if upgrading:
            db.execute("DROP TRIGGER IF EXISTS prevent_overdraft")
        db.execute(OVERDRAFT)
        if upgrading or not tables:
            _check_integrity(db)
            if upgrading and _digest(db, columns) != original:
                raise RuntimeError("Расхождение с резервной копией")
            db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
