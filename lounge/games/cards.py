"""Card identities and base strength, independent of placement."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Card:
    id: str
    name: str
    power: int


CARDS = (
    Card("card_01", "Рождение", 3),
    Card("card_02", "Падение", 7),
    Card("card_03", "Воспоминание", 5),
    Card("card_04", "Предательство", 9),
    Card("card_05", "Наследие", 6),
    Card("card_06", "Выбор", 4),
    Card("card_07", "Битва", 8),
    Card("card_08", "Союз", 6),
    Card("card_09", "Испытание", 10),
    Card("card_10", "Надежда", 5),
    Card("card_11", "Возрождение", 7),
    Card("card_12", "Судьба", 10),
    Card("card_13", "Триумф", 8),
    Card("card_14", "Забвение", 2),
    Card("card_15", "Вечность", 9),
)
