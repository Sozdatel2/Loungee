import asyncio
from dataclasses import dataclass, field
from typing import List, Optional
import time
import uuid


@dataclass
class Game:
    game_type: str
    guild_id: int
    channel_id: int
    host_id: int
    players: List[int] = field(default_factory=list)
    view: object | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    state: str = "lobby"
    created_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    message_id: Optional[int] = None
    game_id: str = field(default_factory=lambda: uuid.uuid4().hex)

    def add_player(self, user_id: int) -> bool:
        if user_id in self.players:
            return False
        self.players.append(user_id)
        return True

    def remove_player(self, user_id: int) -> bool:
        if user_id not in self.players:
            return False
        self.players.remove(user_id)
        return True

    def refresh_timer(self, seconds: int = 900) -> None:
        """Продлевает таймер лобби на N секунд."""
        self.expires_at = time.time() + seconds

    def is_expired(self) -> bool:
        return bool(self.expires_at and time.time() >= self.expires_at)
