import asyncio
import json
import random
import time
import uuid
import logging
import nextcord
from nextcord import Interaction
from nextcord.ext import commands
from lounge.games.roles import get_role
from lounge.settings import CHIPS_WIN, CHIPS_LOSE
from lounge.discord import embeds as E
from lounge.storage.db import record_game_result, ensure_players
from lounge.games.mafia import MafiaRules, ACTIONS, ABSTAIN
from lounge.services.sessions import clock, track, forget


log = logging.getLogger(__name__)


class GameView(nextcord.ui.View):
    async def validate_game(self, interaction: Interaction) -> bool:
        custom_id = (interaction.data or {}).get("custom_id", "")
        parts = custom_id.split(":")
        current = self.mg.cog.get_game(self.mg.channel_id) if self.mg.cog else self.mg
        if (len(parts) < 2 or parts[1] != self.mg.game_id
                or clock.stopped is not None or current is not self.mg):
            await interaction.response.send_message(
                "Это кнопки от старой игры, сэр", ephemeral=True
            )
            return False
        return True


NIGHT_DURATION = 120
DAY_DURATION = 300
VOTE_DURATION = 60


EXECUTION_FLAVORS = [
    "🎩 Дон приказал — и приговор приведён в исполнение.",
    "🔫 Прогремел выстрел в ночи.",
    "🌊 Тело нашли у причала.",
    "🍷 Он отправился на «деловую встречу» и не вернулся.",
    "🚗 Он сел не в ту машину. Больше его не видели.",
    "⚰️ Он узнал слишком много. Увы.",
    "🎻 Он услышал скрипку. Последнюю.",
    "🕴️ Он вошёл в тёмный переулок. Обратно не вышел.",
    "🥀 Судьба настигла его быстрее, чем правосудие.",
    "🎩 Семья вынесла приговор. Обжалованию не подлежит.",
]


class NightActionView(GameView):
    def __init__(self, mafia_game, actor_id: int, action: str):
        super().__init__(timeout=NIGHT_DURATION + 90)
        self.mg = mafia_game
        self.mg.views.append(self)
        self.round = mafia_game.day
        self.actor_id = actor_id
        self.action = action
        self.chosen = None

        candidates = self.mg.action_targets(action, actor_id)

        for uid in candidates[:25]:
            btn = nextcord.ui.Button(
                label=self.mg.short_name(uid),
                style=nextcord.ButtonStyle.secondary,
                custom_id=f"{action}:{self.mg.game_id}:{self.round}:{uid}",
            )
            btn.callback = self._make_callback(uid)
            self.add_item(btn)

    def _make_callback(self, uid: int):
        async def callback(interaction: Interaction):
            if not await self.validate_game(interaction):
                return
            if interaction.user.id != self.actor_id:
                return await interaction.response.send_message(
                    "Это не ваша кнопка, сэр.", ephemeral=True
                )
            if self.chosen is not None:
                return await interaction.response.send_message(
                    "Вы уже сделали выбор, сэр.", ephemeral=True
                )

            if not self.mg.register_action(self.action, self.actor_id, uid, self.round):
                return await interaction.response.send_message(
                    "Это действие уже недоступно, сэр.", ephemeral=True
                )
            self.chosen = uid
            self.mg.maybe_finish_night()

            if self.action == "kill":
                await interaction.response.send_message(
                    f"🎩 Цель выбрана: **{self.mg.short_name(uid)}**. Ждём остальных.",
                    ephemeral=True,
                )
            elif self.action == "heal":
                await interaction.response.send_message(
                    f"💉 Лечите: **{self.mg.short_name(uid)}**. Ждём остальных.",
                    ephemeral=True,
                )
            elif self.action == "check":
                is_mafia = self.mg.role_of(uid) == "mafia"
                await interaction.response.send_message(
                    embed=E.cop_result_embed(self.mg.short_name(uid), is_mafia),
                    ephemeral=True,
                )

            for item in self.children:
                item.disabled = True
            try:
                await interaction.message.edit(view=self)
            except (nextcord.HTTPException, OSError):
                log.debug("Не удалось отключить кнопки %s", self.mg.game_id)


        return callback


class DayView(GameView):
    def __init__(self, mafia_game):
        super().__init__(timeout=DAY_DURATION + 90)
        self.mg = mafia_game
        self.mg.views.append(self)
        self.round = mafia_game.day

        self.to_vote.custom_id = f"day:{self.mg.game_id}:{self.round}:vote"

    @nextcord.ui.button(label="К голосованию", style=nextcord.ButtonStyle.primary, emoji="🗳️")
    async def to_vote(self, button: nextcord.ui.Button, interaction: Interaction):
        if not await self.validate_game(interaction):
            return
        if interaction.user.id != self.mg.host_id:
            return await interaction.response.send_message(
                "Только ведущий может ускорить, сэр.", ephemeral=True
            )
        if not self.mg.accepts("day", self.round):
            return await interaction.response.send_message(
                "Уже не день, сэр.", ephemeral=True
            )
        self.mg._day_finished = True
        for task in self.mg._day_tasks:
            if not task.done():
                task.cancel()
        if self.mg.cog and self.mg.channel:
            asyncio.create_task(self.mg.cog.start_vote(self.mg))
        self.stop()
        await interaction.response.send_message("⏩ Ведущий ускорил обсуждение.", ephemeral=False)


class VoteView(GameView):
    def __init__(self, mafia_game):
        super().__init__(timeout=VOTE_DURATION + 90)
        self.mg = mafia_game
        self.mg.views.append(self)
        self.round = mafia_game.day

        for uid in sorted(self.mg.alive, key=self.mg.seats.get):
            btn = nextcord.ui.Button(
                label=self.mg.short_name(uid),
                style=nextcord.ButtonStyle.secondary,
                custom_id=f"vote:{self.mg.game_id}:{self.round}:{uid}",
            )
            btn.callback = self._make_vote_callback(uid)
            self.add_item(btn)

        abstain = nextcord.ui.Button(
            label="Воздержаться",
            style=nextcord.ButtonStyle.danger,
            emoji="🤐",
            custom_id=f"vote:{self.mg.game_id}:{self.round}:abstain",
        )
        abstain.callback = self._abstain_callback
        self.add_item(abstain)

    def _make_vote_callback(self, target_id: int):
        async def callback(interaction: Interaction):
            if not await self.validate_game(interaction):
                return
            voter_id = interaction.user.id
            if not self.mg.accepts("vote", self.round) or target_id not in self.mg.alive:
                return await interaction.response.send_message("Голосование уже недоступно, сэр.", ephemeral=True)
            if voter_id not in self.mg.alive:
                return await interaction.response.send_message(
                    "Мёртвые не голосуют, сэр.", ephemeral=True
                )
            if voter_id in self.mg.votes:
                return await interaction.response.send_message(
                    "Вы уже голосовали, сэр.", ephemeral=True
                )

            if target_id == voter_id:
                self.mg.register_vote(voter_id, ABSTAIN, self.round)
                self.mg.maybe_finish_vote()
                await interaction.response.send_message(
                    "🤐 За себя нельзя, сэр. Ваш голос засчитан как **воздержание**.",
                    ephemeral=True,
                )
                return

            self.mg.register_vote(voter_id, target_id, self.round)
            self.mg.maybe_finish_vote()
            await interaction.response.send_message(
                f"🗳️ Голос за **{self.mg.short_name(target_id)}** принят.",
                ephemeral=True,
            )

        return callback

    async def _abstain_callback(self, interaction: Interaction):
        if not await self.validate_game(interaction):
            return
        voter_id = interaction.user.id
        if not self.mg.accepts("vote", self.round):
            return await interaction.response.send_message("Голосование уже недоступно, сэр.", ephemeral=True)
        if voter_id not in self.mg.alive:
            return await interaction.response.send_message(
                "Мёртвые не голосуют, сэр.", ephemeral=True
            )
        if voter_id in self.mg.votes:
            return await interaction.response.send_message(
                "Вы уже голосовали, сэр.", ephemeral=True
            )
        self.mg.register_vote(voter_id, ABSTAIN, self.round)
        self.mg.maybe_finish_vote()
        await interaction.response.send_message(
            "🤐 Вы воздержались.", ephemeral=True
        )


class MafiaGame(MafiaRules):
    def __init__(self, mode: str, guild_id: int, channel_id: int, host_id: int, players: list[int]):
        self.game_id: str = uuid.uuid4().hex
        super().__init__(mode, players)
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.host_id = host_id
        self.created_at = time.time()
        self.finished_at = None
        self.message_id = None
        self.views = []
        self._night_tasks = []
        self._day_tasks = []
        self._vote_tasks = []

        self.channel = None
        self.cog = None

    def cancel_timers(self) -> None:
        for view in self.views:
            view.stop()
        self.views.clear()
        for task in self._night_tasks + self._day_tasks + self._vote_tasks:
            if task is not asyncio.current_task(loop=task.get_loop()) and not task.done():
                task.cancel()

    def short_name(self, user_id: int) -> str:
        if self.channel and self.channel.guild:
            member = self.channel.guild.get_member(user_id)
            if member:
                return f"{self.seats[user_id]}. {member.display_name[:30]}"
        return f"Игрок {self.seats[user_id]}"

    def mention(self, user_id: int) -> str:
        return f"<@{user_id}>"

    def dead_log_formatted(self) -> list[tuple[str, str]]:
        return [(self.mention(uid), reason) for uid, reason in self.dead_log]

    def maybe_finish_night(self) -> None:
        if not self.accepts("night", self.day):
            return
        if self.received_night_actions() >= self.expected_night_actions():
            self._night_finished = True
            for task in self._night_tasks:
                if not task.done():
                    task.cancel()
            if self.cog and self.channel:
                asyncio.create_task(self.cog.resolve_night(self))

    def maybe_finish_vote(self) -> None:
        if not self.accepts("vote", self.day):
            return
        if len(self.votes) >= len(self.alive):
            self._vote_finished = True
            for task in self._vote_tasks:
                if not task.done():
                    task.cancel()
            if self.cog and self.channel:
                asyncio.create_task(self.cog.resolve_vote(self))


class Mafia(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.games: dict[int, MafiaGame] = {}

    def get_game(self, channel_id: int):
        return self.games.get(channel_id)

    def remove_game(self, channel_id: int) -> None:
        game = self.games.pop(channel_id, None)
        if game:
            game.cancel_timers()

    def cancel_game(self, channel_id: int) -> bool:
        game = self.get_game(channel_id)
        if game is None or game.phase in ("ended", "cancelled"):
            return False
        game.phase = "cancelled"
        self.remove_game(channel_id)
        return True

    def cog_unload(self):
        for channel_id in tuple(self.games):
            self.cancel_game(channel_id)

    def has_active_game(self, channel_id: int) -> bool:
        return channel_id in self.games

    async def _abort_game(self, game: MafiaGame, error: Exception) -> None:
        log.error("Сбой игры %s в фазе %s (%s)", game.game_id, game.phase, type(error).__name__)
        game.phase = "cancelled"
        if self.get_game(game.channel_id) is game:
            self.remove_game(game.channel_id)
        await forget(self.bot, game.game_id)
        try:
            await game.channel.send(
                "❌ Партия отменена. Проверьте доступность ЛС от бота. "
                "Создайте новое лобби; если ошибка повторяется, сообщите администратору."
            )
        except (nextcord.HTTPException, OSError):
            log.warning("Не удалось сообщить об остановке игры в канале %s", game.channel_id)

    async def _send_phase(self, game: MafiaGame, *args, **kwargs) -> bool:
        try:
            message = await game.channel.send(*args, **kwargs)
            if "embed" in kwargs and self.get_game(game.channel_id) is game:
                game.message_id = message.id
                await track(self.bot, game.game_id, "mafia", game.guild_id, game.channel_id, message.id)
        except Exception as e:
            await self._abort_game(game, e)
            return False
        return self.get_game(game.channel_id) is game

    async def start_game(self, interaction: Interaction, mode: str, players: list[int], game_id=None) -> None:
        channel_id = interaction.channel_id
        if self.has_active_game(channel_id):
            return
        host_id = interaction.user.id
        guild_id = interaction.guild_id

        game = MafiaGame(
            mode=mode,
            guild_id=guild_id,
            channel_id=channel_id,
            host_id=host_id,
            players=players,
        )
        if game_id:
            game.game_id = game_id
        game.assign_roles(random.sample(players, len(players)))
        game.channel = interaction.channel
        game.cog = self

        self.games[channel_id] = game

        guild = interaction.guild
        try:
            await track(self.bot, game.game_id, "mafia", guild_id, channel_id, getattr(interaction.message, "id", None))
            await ensure_players(guild_id, [(uid, getattr(guild.get_member(uid), "display_name", str(uid)))
                                            for uid in players])
            await self.deliver(game, guild, players, self.role_message)
        except Exception as error:
            if self.get_game(channel_id) is game:
                await self._abort_game(game, error)
            return
        game.day = 1
        await self.start_night(game)

    async def deliver(self, game, guild, users, build):
        limit = asyncio.Semaphore(3)

        async def send(uid):
            async with limit:
                if self.get_game(game.channel_id) is not game:
                    return
                member = guild.get_member(uid) or await guild.fetch_member(uid)
                if self.get_game(game.channel_id) is game:
                    await member.send(**build(game, uid))

        results = await asyncio.gather(*(send(uid) for uid in users), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result

    @staticmethod
    def role_message(game, uid):
        key = game.role_of(uid)
        role = get_role(key)
        embed = nextcord.Embed(title=f"{role['emoji']} Ваша роль: {role['name']}",
                               description=role["desc"], color=role["color"])
        embed.set_footer(text=E.footer_text())
        if key == "mafia":
            mates = [m for m in game.mafia_ids() if m != uid]
            if mates:
                embed.add_field(name="🎩 Ваши сообщники", value="\n".join(f"• <@{m}>" for m in mates))
        return {"embed": embed}

    @staticmethod
    def night_message(game, uid):
        action = ACTIONS[game.role_of(uid)]
        if action == "kill":
            mates = [game.mention(m) for m in game.mafia_ids() if m != uid and m in game.alive]
            targets = [game.mention(t) for t in game.action_targets(action, uid)]
            embed = E.night_mafia_embed(game.day, targets, mates)
        elif action == "check":
            embed = E.night_cop_embed(game.day)
        else:
            embed = E.night_doctor_embed(game.day)
        return {"embed": embed, "view": NightActionView(game, uid, action)}

    async def start_night(self, game: MafiaGame) -> None:
        if game.phase not in ("setup", "resolving_vote") or self.get_game(game.channel_id) is not game:
            return
        game.cancel_timers()
        game.phase = "night"
        game.reset_round()
        game._night_tasks.clear()
        guild = game.channel.guild
        embed = E.night_announce_embed(game.day, len(game.alive), guild_name=guild.name)
        if not await self._send_phase(game, embed=embed):
            return
        try:
            await self.deliver(game, guild, [uid for uid, _ in game.night_actors()], self.night_message)
        except Exception as error:
            if self.get_game(game.channel_id) is game:
                await self._abort_game(game, error)
            return
        if game.accepts("night", game.day):
            game._night_tasks.append(asyncio.create_task(self._night_timer(game)))

    async def _night_timer(self, game: MafiaGame) -> None:
        try:
            await clock.until(clock.now() + NIGHT_DURATION)
        except asyncio.CancelledError:
            return
        if game.accepts("night", game.day):
            game._night_finished = True
            await self.resolve_night(game)

    async def resolve_night(self, game: MafiaGame) -> None:
        if game.phase != "night" or self.get_game(game.channel_id) is not game:
            return
        game.phase = "resolving"

        decision = game.decide_night()
        saved = decision.saved
        victim_name = game.short_name(decision.victim) if decision.victim is not None else None

        guild_name = game.channel.guild.name if game.channel.guild else "Lounge"
        morning = E.morning_embed(game.day, victim_name, saved, guild_name=guild_name)
        if not await self._send_phase(game, embed=morning):
            return

        winner = game.winning_side()
        if winner:
            await self.end_game(game, winner)
            return

        await self.start_day(game)

    async def start_day(self, game: MafiaGame) -> None:
        if game.phase != "resolving" or self.get_game(game.channel_id) is not game:
            return
        game.cancel_timers()
        game.phase = "day"
        game.votes.clear()
        game._day_finished = False
        game._day_tasks.clear()

        guild_name = game.channel.guild.name if game.channel.guild else "Lounge"
        alive_mentions = [f"{game.seats[uid]}. {game.mention(uid)}" for uid in game.players if uid in game.alive]
        dead_log = game.dead_log_formatted()
        embed = E.day_embed(game.day, alive_mentions, dead_log, guild_name=guild_name)
        view = DayView(game)
        if not await self._send_phase(game, embed=embed, view=view):
            return

        if not game.accepts("day", game.day):
            return
        task = asyncio.create_task(self._day_timer(game))
        game._day_tasks.append(task)

    async def _day_timer(self, game: MafiaGame) -> None:
        try:
            await clock.until(clock.now() + DAY_DURATION)
        except asyncio.CancelledError:
            return
        if game.accepts("day", game.day):
            game._day_finished = True
            await self.start_vote(game)

    async def start_vote(self, game: MafiaGame) -> None:
        if game.phase != "day" or self.get_game(game.channel_id) is not game:
            return
        game.cancel_timers()
        game.phase = "vote"
        game.votes.clear()
        game._vote_finished = False
        game._vote_tasks.clear()

        guild_name = game.channel.guild.name if game.channel.guild else "Lounge"
        embed = E.vote_embed(game.day, len(game.alive), guild_name=guild_name)
        view = VoteView(game)
        if not await self._send_phase(game, embed=embed, view=view):
            return

        if not game.accepts("vote", game.day):
            return
        task = asyncio.create_task(self._vote_timer(game))
        game._vote_tasks.append(task)

    async def _vote_timer(self, game: MafiaGame) -> None:
        try:
            await clock.until(clock.now() + VOTE_DURATION)
        except asyncio.CancelledError:
            return
        if game.accepts("vote", game.day):
            game._vote_finished = True
            await self.resolve_vote(game)

    async def resolve_vote(self, game: MafiaGame) -> None:
        if game.phase != "vote" or self.get_game(game.channel_id) is not game:
            return
        game.phase = "resolving_vote"
        guild_name = game.channel.guild.name if game.channel.guild else "Lounge"

        decision = game.decide_vote()
        results = {game.short_name(uid): count for uid, count in decision.counts.items()}
        if decision.empty_rounds >= 2:
            await self.close_table(game, "Два раунда без действий. Стол закрыт без наград.")
            return
        if decision.victim is None:
            text = "Голоса разделились." if results else "Нет голосов за казнь."
            if decision.empty_rounds:
                text += " Ещё один раунд без действий закроет стол без наград."
            embed = E.vote_result_no_execution_embed(game.day, results or None, text, guild_name=guild_name)
        else:
            uid = decision.victim
            embed = E.vote_result_execution_embed(game.day, results, game.short_name(uid), game.role_of(uid),
                                                   random.choice(EXECUTION_FLAVORS), guild_name=guild_name)
        if not await self._send_phase(game, embed=embed):
            return
        winner = game.winning_side()
        if winner:
            await self.end_game(game, winner)
        else:
            await self._next_night(game)

    async def _next_night(self, game: MafiaGame) -> None:
        if game.phase != "resolving_vote" or self.get_game(game.channel_id) is not game:
            return
        game.day += 1
        await self.start_night(game)

    async def close_table(self, game, reason=None):
        if self.get_game(game.channel_id) is not game or not self.cancel_game(game.channel_id):
            return False
        await forget(self.bot, game.game_id)
        if reason:
            try:
                await game.channel.send(reason)
            except (nextcord.HTTPException, OSError):
                log.warning("Не удалось сообщить об отмене %s", game.game_id)
        return True

    async def resume_games(self, seconds):
        if seconds > 60:
            for game in list(self.games.values()):
                await self.close_table(game, "Партия прервана из-за потери связи. Наград нет.")

    @commands.Cog.listener()
    async def on_member_remove(self, member):
        for game in list(self.games.values()):
            if member.guild.id != game.guild_id:
                continue
            if member.id in game.alive:
                await self.close_table(game, "Участник покинул сервер. Партия закрыта без наград.")
            elif member.id == game.host_id:
                game.host_id = next(uid for uid in game.players if uid in game.alive)
                await self._send_phase(game, f"Новый ведущий — <@{game.host_id}>.")

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel):
        game = self.get_game(channel.id)
        if game:
            await self.close_table(game)

    @commands.Cog.listener()
    async def on_guild_remove(self, guild):
        for game in list(self.games.values()):
            if game.guild_id == guild.id:
                await self.close_table(game)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload):
        game = self.get_game(payload.channel_id)
        if game and game.message_id == payload.message_id:
            await self.close_table(game, "Сообщение партии удалено. Партия закрыта без наград.")

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload):
        game = self.get_game(payload.channel_id)
        if game and game.message_id in payload.message_ids:
            await self.close_table(game, "Сообщение партии удалено. Партия закрыта без наград.")

    async def end_game(self, game: MafiaGame, winner: str) -> None:
        if game.phase in ("ended", "cancelled") or self.get_game(game.channel_id) is not game:
            return
        game.cancel_timers()
        game.phase = "ended"
        game.finished_at = time.time()
        duration_sec = int(game.finished_at - game.created_at)

        guild_name = game.channel.guild.name if game.channel.guild else "Lounge"

        title = "🎩 Победа МАФИИ!" if winner == "mafia" else "👤 Победа МИРНЫХ!"
        color = E.DARK_RED if winner == "mafia" else E.GREEN

        winners = game.winners(winner)

        lines = []
        for uid in game.players:
            role_key = game.role_of(uid)
            role = get_role(role_key)
            status = "💀" if uid in game.dead else "✅"
            win_mark = "🏆" if uid in winners else "  "
            lines.append(f"{status} {win_mark} <@{uid}> — {role['emoji']} {role['name']}")

        roster = {str(uid): game.role_of(uid) for uid in game.players}
        roster_json = json.dumps(roster, ensure_ascii=False)
        winner_id = next(iter(winners)) if len(winners) == 1 else None

        results_saved = True
        try:
            await record_game_result(
                winning_side=winner, started_at=game.created_at,
                game_id=game.game_id,
                guild_id=game.guild_id,
                game_type=f"mafia_{game.mode}",
                channel_id=game.channel_id,
                host_id=game.host_id,
                players_json=roster_json,
                winner_id=winner_id,
                duration_sec=duration_sec,
                rewards=[(uid, uid in winners, CHIPS_WIN if uid in winners else CHIPS_LOSE)
                         for uid in game.players],
            )
        except Exception:
            log.exception("Не удалось сохранить результаты игры %s", game.game_id)
            results_saved = False

        mins = duration_sec // 60
        secs = duration_sec % 60
        duration_str = f"{mins} мин {secs} сек" if mins > 0 else f"{secs} сек"

        embed = nextcord.Embed(
            title=title,
            description=(
                f"🏆 **Победившая сторона: {'Мафия' if winner == 'mafia' else 'Мирные жители'}.**\n"
                "Победа засчитывается всей стороне, включая выбывших участников.\n\n"
                + "\n".join(lines)
            ),
            color=color,
        )
        embed.add_field(name="⏱ Длительность", value=duration_str, inline=True)
        embed.add_field(
            name="🪙 Награда",
            value=(f"+{CHIPS_WIN} и 50 XP победителям\n+{CHIPS_LOSE} и 20 XP проигравшим"
                   if results_saved else "Ошибка сохранения: не удалось подтвердить запись результатов и наград."),
            inline=True,
        )
        embed.set_footer(text=E.footer_text(guild_name))

        try:
            await game.channel.send(embed=embed)
            await forget(self.bot, game.game_id)
        except (nextcord.HTTPException, OSError):
            log.warning("Нет подтверждения доставки итога %s", game.game_id)
        finally:
            if self.get_game(game.channel_id) is game:
                self.remove_game(game.channel_id)


def setup(bot: commands.Bot):
    bot.add_cog(Mafia(bot))
