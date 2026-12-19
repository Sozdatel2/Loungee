SYMBOLS = ("🍒", "🍋", "🔔", "💎", "7️⃣")


def payout(reels):
    a, b, c = reels
    if a == b == c:
        return 8
    return 2 if a == b or b == c else 0
