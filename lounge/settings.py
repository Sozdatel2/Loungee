from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = "0.2.0 Beta"
COMMAND_SECONDS = 3
SLOT_SECONDS = 5
MIN_BET, MAX_BET = 1, 1000
INVITE_SECONDS = 60
TURN_SECONDS = 90
MAX_MISSES = 2
CHIPS_WIN = 15
CHIPS_LOSE = 3

GAME_NAMES = {
    "mafia_lite": "Мафия Lite",
    "mafia_full": "Мафия Full",
    "mafia": "Мафия",
    "bunker": "Бункер",
    "spyfall": "Шпион",
    "custom": "Своя игра",
}

BOT_INVITE_URL = "https://discord.com/oauth2/authorize?client_id=1553849798359130194"
