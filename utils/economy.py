from config import MIN_BET, MAX_BET
from database import db

SYMBOLS = ("🍒", "🍋", "🔔", "💎", "7️⃣")


def payout(reels):
    a, b, c = reels
    if a == b == c:
        return 8
    return 2 if a == b or b == c else 0


async def settle(guild, player, bet, reels, event):
    if not MIN_BET <= bet <= MAX_BET:
        raise ValueError(f"Ставка от {MIN_BET} до {MAX_BET} фишек, сэр.")
    delta = bet * (payout(reels) - 1)
    return await db.change_balance(guild, player, delta, required=bet,
                                   reason="slots", game_id=f"slots:{event}")
