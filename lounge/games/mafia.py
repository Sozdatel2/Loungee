"""Mafia rules. Seats are stable for the whole game, including after elimination."""
from collections import Counter
from dataclasses import dataclass
from typing import Iterable

LIMITS = {"lite": (4, 6), "full": (7, 15)}
ACTIONS = {"mafia": "kill", "doctor": "heal", "cop": "check"}
ABSTAIN = -1


@dataclass(frozen=True)
class NightResult:
    victim: int | None
    saved: bool


@dataclass(frozen=True)
class VoteResult:
    counts: dict[int, int]
    victim: int | None
    empty_rounds: int


def leader(counts: Counter[int]) -> int | None:
    top = counts.most_common(2)
    if not top or (len(top) == 2 and top[0][1] == top[1][1]):
        return None
    return top[0][0]


class MafiaRules:
    def __init__(self, mode: str, players: list[int]):
        low, high = LIMITS[mode]
        if not low <= len(players) <= high or len(set(players)) != len(players):
            raise ValueError("Invalid Mafia roster")
        self.mode = mode
        self.players = players.copy()
        self.seats = {uid: i for i, uid in enumerate(players, 1)}
        self.roles: dict[int, str] = {}
        self.alive = set(players)
        self.dead: set[int] = set()
        self.dead_log: list[tuple[int, str]] = []
        self.day = 0
        self.phase = "setup"
        self.last_self_heal_day: int | None = None
        self.empty_rounds = 0
        self.mafia_votes: dict[int, int] = {}
        self.doctor_target: int | None = None
        self.cop_checks: dict[int, bool] = {}
        self.votes: dict[int, int] = {}
        self._night_finished = self._day_finished = self._vote_finished = False

    def assign_roles(self, order: list[int]) -> None:
        if sorted(order) != sorted(self.players):
            raise ValueError("Invalid deal")
        n = len(order)
        specials = ["mafia"]
        if self.mode == "full":
            specials = ["mafia"] * (1 if n == 7 else 2 if n <= 9 else 3) + ["cop", "doctor"]
        self.roles = dict(zip(order, specials + ["civilian"] * (n - len(specials)), strict=True))

    def role_of(self, user_id: int) -> str:
        return self.roles.get(user_id, "civilian")

    def mafia_ids(self) -> list[int]:
        return [uid for uid in self.players if self.role_of(uid) == "mafia"]

    def is_alive(self, user_id: int) -> bool:
        return user_id in self.alive

    def kill(self, user_id: int, reason: str) -> None:
        self.alive.remove(user_id)
        self.dead.add(user_id)
        self.dead_log.append((user_id, reason))

    def reset_round(self) -> None:
        self.mafia_votes.clear()
        self.doctor_target = None
        self.cop_checks.clear()
        self.votes.clear()
        self._night_finished = self._day_finished = self._vote_finished = False

    def accepts(self, phase: str, round_number: int) -> bool:
        return (self.phase == phase and self.day == round_number
                and not getattr(self, f"_{phase}_finished", False))

    def night_actors(self) -> Iterable[tuple[int, str]]:
        for uid in self.players:
            action = ACTIONS.get(self.role_of(uid))
            if action and uid in self.alive:
                yield uid, action

    def action_targets(self, action: str, actor_id: int) -> list[int]:
        if actor_id not in self.alive or ACTIONS.get(self.role_of(actor_id)) != action:
            return []
        can_heal_self = action == "heal" and self.last_self_heal_day != self.day - 1
        return [uid for uid in self.players if uid in self.alive
                and (uid != actor_id or can_heal_self)
                and (action != "kill" or self.role_of(uid) != "mafia")]

    def register_action(self, action: str, actor_id: int, target_id: int,
                        round_number: int | None = None) -> bool:
        if not self.accepts("night", self.day if round_number is None else round_number):
            return False
        if target_id not in self.action_targets(action, actor_id):
            return False
        if action == "kill":
            if actor_id in self.mafia_votes:
                return False
            self.mafia_votes[actor_id] = target_id
        elif action == "heal":
            if self.doctor_target is not None:
                return False
            self.doctor_target = target_id
            if target_id == actor_id:
                self.last_self_heal_day = self.day
        elif action == "check":
            if self.cop_checks:
                return False
            self.cop_checks[target_id] = self.role_of(target_id) == "mafia"
        return True

    def expected_night_actions(self) -> int:
        return sum(1 for _ in self.night_actors())

    def received_night_actions(self) -> int:
        return len(self.mafia_votes) + int(bool(self.cop_checks)) + int(self.doctor_target is not None)

    def decide_night(self) -> NightResult:
        victim = leader(Counter(self.mafia_votes.values()))
        saved = victim is not None and victim == self.doctor_target
        if victim is not None and not saved:
            self.kill(victim, f"убит ночью {self.day}")
        return NightResult(None if saved else victim, saved)

    def register_vote(self, voter: int, target: int, round_number: int) -> bool:
        if (not self.accepts("vote", round_number) or voter not in self.alive
                or voter in self.votes or (target != ABSTAIN and target not in self.alive)):
            return False
        self.votes[voter] = ABSTAIN if target == voter else target
        return True

    def decide_vote(self) -> VoteResult:
        counts = Counter(uid for uid in self.votes.values() if uid != ABSTAIN)
        victim = leader(counts)
        if victim is not None:
            self.kill(victim, f"казнён днём {self.day}")
        # An explicit abstention is a response even though it has no target.
        active = self.received_night_actions() or self.votes
        self.empty_rounds = 0 if active else self.empty_rounds + 1
        return VoteResult(dict(counts), victim, self.empty_rounds)

    def winning_side(self) -> str | None:
        remaining = self.alive.intersection(self.mafia_ids())
        if not remaining:
            return "civilians"
        if len(remaining) * 2 >= len(self.alive):
            return "mafia"
        return None

    def winners(self, side: str) -> set[int]:
        mafia = set(self.mafia_ids())
        return mafia if side == "mafia" else set(self.players) - mafia
