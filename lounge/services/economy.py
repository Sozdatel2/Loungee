from lounge.settings import MIN_BET, MAX_BET
from lounge.storage import db
from lounge.games.slots import payout

TITLES = {1: "Гость", 5: "Завсегдатай", 10: "Джентльмен", 15: "Почётный гость",
          20: "Аристократ", 30: "Магнат", 40: "Член высшего общества", 50: "Легенда Lounge"}


def level_info(xp):
    level = 1 + xp // 100
    return level, TITLES[max(n for n in TITLES if n <= level)], xp % 100


async def settle(guild, player, bet, reels, event):
    if not MIN_BET <= bet <= MAX_BET:
        raise ValueError(f"Ставка от {MIN_BET} до {MAX_BET} фишек, сэр.")
    return await db.settle_slot(guild, player, f"slots:{event}", bet, reels, payout(reels))
