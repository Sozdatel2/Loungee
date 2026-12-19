"""Pure rules for a two-player Deck of Fates duel."""

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Literal

from .cards import CARDS, Card
from lounge.settings import MAX_MISSES

HAND_SIZE = 5
ROWS = ("past", "present", "future")


@dataclass(frozen=True, slots=True)
class Board:
    past: tuple[Card, ...] = ()
    present: tuple[Card, ...] = ()
    future: tuple[Card, ...] = ()

    @property
    def score(self) -> int:
        past = max((c.power for c in self.past), default=0)
        present = sum(c.power for c in self.present)
        future = sum(c.power for c in self.future) // len(self.future) if self.future else 0
        return past + present + future

    def place(self, card: Card, row: str) -> "Board":
        if row not in ROWS:
            raise ValueError("Недоступный ряд.")
        return replace(self, **{row: (*getattr(self, row), card)})


@dataclass(frozen=True, slots=True)
class Seat:
    user_id: int
    board: Board
    remaining: int


@dataclass(frozen=True, slots=True)
class Outcome:
    winner: int | None
    reason: Literal["score", "resign", "timeout"]


@dataclass(frozen=True, slots=True)
class Duel:
    players: tuple[int, int]
    hands: tuple[tuple[Card, ...], tuple[Card, ...]] = field(repr=False)
    boards: tuple[Board, Board] = (Board(), Board())
    misses: tuple[int, int] = (0, 0)
    current: int = 0
    outcome: Outcome | None = None

    @classmethod
    def deal(cls, first: int, second: int, deck: Sequence[Card]) -> "Duel":
        if first == second or len(deck) != len(CARDS) or set(deck) != set(CARDS):
            raise ValueError("Для дуэли нужны два разных игрока и полная колода.")
        return cls((first, second), (tuple(deck[:HAND_SIZE]), tuple(deck[HAND_SIZE:2 * HAND_SIZE])))

    @property
    def turn(self) -> int:
        return self.players[self.current]

    def public_seats(self) -> tuple[Seat, ...]:
        return tuple(Seat(uid, board, len(hand))
                     for uid, board, hand in zip(self.players, self.boards, self.hands))

    def hand(self, user_id: int) -> tuple[Card, ...]:
        if self.outcome or user_id != self.turn:
            raise ValueError("Сейчас нельзя сделать ход.")
        return self.hands[self.current]

    def card(self, user_id: int, card_id: str) -> Card:
        for card in self.hand(user_id):
            if card.id == card_id:
                return card
        raise ValueError("Этой карты нет в руке.")

    def preview(self, user_id: int, card_id: str) -> dict[str, int]:
        card = self.card(user_id, card_id)
        board = self.boards[self.current]
        return {row: board.place(card, row).score - board.score for row in ROWS}

    def play(self, user_id: int, card_id: str, row: str) -> "Duel":
        card = self.card(user_id, card_id)
        i = self.current
        hands, boards, misses = list(self.hands), list(self.boards), list(self.misses)
        hands[i] = tuple(c for c in hands[i] if c != card)
        boards[i] = boards[i].place(card, row)
        misses[i] = 0
        state = replace(self, hands=tuple(hands), boards=tuple(boards), misses=tuple(misses))
        if not any(hands):
            a, b = boards[0].score, boards[1].score
            winner = None if a == b else self.players[0 if a > b else 1]
            return replace(state, outcome=Outcome(winner, "score"))
        return replace(state, current=1 - i if hands[1 - i] else i)

    def resign(self, user_id: int) -> "Duel":
        if self.outcome or user_id not in self.players:
            raise ValueError("Нельзя сдаться в этой партии.")
        return replace(self, outcome=Outcome(self.players[1 - self.players.index(user_id)], "resign"))

    def timeout(self) -> "Duel":
        if self.outcome:
            raise ValueError("Партия завершена.")
        misses = list(self.misses)
        misses[self.current] += 1
        other = 1 - self.current
        if misses[self.current] >= MAX_MISSES:
            return replace(self, misses=tuple(misses), outcome=Outcome(self.players[other], "timeout"))
        return replace(self, misses=tuple(misses), current=other if self.hands[other] else self.current)
