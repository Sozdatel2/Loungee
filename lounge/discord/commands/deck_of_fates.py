import asyncio
import logging
import random
import time
import uuid

import nextcord
from nextcord.ext import commands
from nextcord import SlashOption

from lounge.settings import INVITE_SECONDS, TURN_SECONDS
from lounge.discord.embeds import PURPLE, footer_text
from lounge.discord.views import GUILD, Confirm
from lounge.games.cards import CARDS
from lounge.games.deck import Duel
from lounge.services.sessions import clock, track, forget
from lounge.storage import db

ROWS = {"past": "Прошлое", "present": "Настоящее", "future": "Будущее"}


class Session:
    def __init__(self, guild, first, second):
        self.game_id = uuid.uuid4().hex
        self.players = (first, second)
        self.state = None
        self.guild = guild
        self.lock = asyncio.Lock()
        self.version = 0
        self.pending = True
        self.timer = None
        self.message = None
        self.view = None

    @property
    def turn(self):
        return self.state.turn


class Menu(nextcord.ui.View):
    """Each menu belongs to exactly one generation of a session."""
    def __init__(self, cog, game):
        super().__init__(timeout=TURN_SECONDS + 90)
        self.cog, self.game, self.version = cog, game, game.version

    def button(self, label, action, style=nextcord.ButtonStyle.primary):
        button = nextcord.ui.Button(label=label, style=style)

        async def click(interaction):
            await self.cog.action(self, interaction, action)

        button.callback = click
        self.add_item(button)

    def select(self, options, card=None):
        selector = nextcord.ui.Select(options=options, placeholder="Выберите карту" if not card else "Выберите ряд")

        async def choose(interaction):
            value = interaction.data["values"][0]
            if card is None:
                await self.cog.action(self, interaction, "row", value)
            else:
                await self.cog.action(self, interaction, "play", card, value)

        selector.callback = choose
        self.add_item(selector)


class Rematch(nextcord.ui.View):
    def __init__(self, cog, players):
        super().__init__(timeout=INVITE_SECONDS)
        self.cog, self.players = cog, players
        self.deadline = asyncio.get_running_loop().time() + INVITE_SECONDS

    @nextcord.ui.button(label="Предложить реванш", style=nextcord.ButtonStyle.primary)
    async def again(self, button, interaction):
        uid = interaction.user.id
        if uid not in self.players or asyncio.get_running_loop().time() >= self.deadline:
            return await interaction.response.send_message("Реванш недоступен.", ephemeral=True)
        other = next(p for p in self.players if p != uid)
        await self.cog.invite(interaction, other)


class DeckOfFates(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.games = {}
        self.messages = {}

    def live(self, game):
        return self.games.get((game.guild, game.players[0])) is game

    def cleanup(self, game):
        if game.message and self.messages.get(game.message.id) is game:
            del self.messages[game.message.id]
        if game.timer and game.timer is not asyncio.current_task(loop=game.timer.get_loop()):
            game.timer.cancel()
        if game.view:
            game.view.stop()
        for player in game.players:
            key = (game.guild, player)
            if self.games.get(key) is game:
                del self.games[key]

    def cog_unload(self):
        for game in set(self.games.values()):
            self.cleanup(game)

    def create_embed(self, game, remaining=TURN_SECONDS):
        end = int(time.time() + remaining)
        embed = nextcord.Embed(title="🔮 Колода Судеб", color=PURPLE,
            description=f"Ход <@{game.turn}> · до <t:{end}:T> (<t:{end}:R>)")
        for i, seat in enumerate(game.state.public_seats(), 1):
            lines = [f"<@{seat.user_id}> · **{seat.board.score} очк.** · В руке {seat.remaining}"]
            for row, name in ROWS.items():
                cards = ", ".join(f"{c.name} ({c.power})" for c in getattr(seat.board, row))
                lines.append(f"**{name}** · {cards or '—'}")
            embed.add_field(name=f"Игрок {i}", value="\n".join(lines), inline=False)
        embed.set_footer(text=footer_text())
        return embed

    @nextcord.slash_command(name="deck-start", contexts=GUILD, description="Предложить дуэль в Колоде Судеб")
    async def deck_start(self, interaction: nextcord.Interaction,
                         opponent: nextcord.Member = SlashOption(description="Соперник")):
        if opponent.bot or opponent.id == interaction.user.id:
            return await interaction.response.send_message("Выберите другого игрока, сэр.", ephemeral=True)
        await self.invite(interaction, opponent.id)

    async def invite(self, interaction, opponent):
        guild, first = interaction.guild_id, interaction.user.id
        if clock.stopped is not None or not guild or any((guild, p) in self.games for p in (first, opponent)):
            return await interaction.response.send_message("Нужны два свободных игрока на сервере.", ephemeral=True)
        game = Session(guild, first, opponent)
        game.channel_id = interaction.channel_id
        self.games[guild, first] = game
        async with game.lock:
            try:
                game.view = Menu(self, game)
                game.view.button("Принять", "accept", nextcord.ButtonStyle.success)
                game.view.button("Отклонить", "decline", nextcord.ButtonStyle.danger)
                await interaction.response.send_message(
                    f"🎴 <@{opponent}>, <@{first}> приглашает Вас в DoF. На ответ {INVITE_SECONDS} сек.",
                    view=game.view, allowed_mentions=nextcord.AllowedMentions(users=[nextcord.Object(id=opponent)]))
                game.message = await interaction.original_message()
                # Bot-authenticated edits also work after the interaction token expires.
                if isinstance(game.message, nextcord.InteractionMessage):
                    game.message = interaction.channel.get_partial_message(game.message.id)
                self.messages[game.message.id] = game
                try:
                    await track(self.bot, game.game_id, "deck", guild, game.channel_id, game.message.id)
                except Exception:
                    await self.finish(game, "Не удалось открыть стол. Попробуйте позже.")
                    raise
                self.arm(game, INVITE_SECONDS)
            except BaseException:
                self.cleanup(game)
                raise

    def arm(self, game, delay):
        if game.timer and game.timer is not asyncio.current_task(loop=game.timer.get_loop()):
            game.timer.cancel()
        game.deadline = clock.now() + delay

        async def timer(version):
            await clock.until(game.deadline)
            await self.expire(game, version)

        game.timer = asyncio.create_task(timer(game.version))

    async def expire(self, game, version):
        async with game.lock:
            if not self.live(game) or game.version != version:
                return
            if game.pending:
                return await self.finish(game, "⌛ Приглашение истекло.")
            game.state = game.state.timeout()
            await self.advance(game)

    async def finish(self, game, text, rematch=False):
        self.cleanup(game)
        view = Rematch(self, game.players) if rematch else None
        try:
            await game.message.edit(content=text, embed=None, view=view, allowed_mentions=nextcord.AllowedMentions.none())
        except nextcord.NotFound:
            pass
        except (nextcord.HTTPException, OSError):
            logging.warning("Не удалось закрыть сообщение DoF %s", game.game_id)
            return False
        await forget(self.bot, game.game_id)
        return True

    async def advance(self, game):
        outcome = game.state.outcome
        if outcome is None:
            return await self.render(game)
        scores = [board.score for board in game.state.boards]
        result = "Ничья!" if outcome.winner is None else f"Победил <@{outcome.winner}>!"
        reason = {"resign": "Сдача", "timeout": "Два пропуска", "score": "Финал"}[outcome.reason]
        text = f"🎴 {reason} · <@{game.players[0]}> — {scores[0]} · <@{game.players[1]}> — {scores[1]}. {result}"
        if getattr(self.bot, "track_sessions", False) is True:
            try:
                await db.record_duel(game.game_id, game.guild, game.channel_id, game.players, scores,
                                     outcome.winner, outcome.reason, game.started_at)
            except Exception:
                logging.exception("Ошибка сохранения DoF %s", game.game_id)
                text += " Не удалось подтвердить запись результата."
        return await self.finish(game, text, True)

    async def render(self, game):
        game.version += 1
        game.view.stop()
        game.view = Menu(self, game)
        game.view.button("Сделать ход", "hand")
        game.view.button("Сдаться", "resign", nextcord.ButtonStyle.danger)
        try:
            await game.message.edit(content=None, embed=self.create_embed(game), view=game.view)
        except (nextcord.HTTPException, OSError):
            await self.finish(game, "Не удалось обновить стол. Дуэль закрыта.")
            return False
        self.arm(game, TURN_SECONDS)
        return True

    async def action(self, menu, interaction, action, card=None, row=None):
        game, uid = menu.game, interaction.user.id
        reply = interaction.response
        async with game.lock:
            if (not self.live(game) or menu.version != game.version or clock.stopped is not None
                    or interaction.guild_id != game.guild or uid not in game.players or clock.now() >= game.deadline):
                return await reply.send_message("Этот ход недоступен, сэр.", ephemeral=True)
            if game.pending:
                if uid != game.players[1] or action not in ("accept", "decline"):
                    return await reply.send_message("Решение за соперником.", ephemeral=True)
                await reply.defer()
                if action == "decline":
                    return await self.finish(game, "Приглашение отклонено.")
                if (game.guild, uid) in self.games:
                    return await self.finish(game, "Игрок уже занят.")
                self.games[game.guild, uid] = game
                game.pending = False
                game.started_at = time.time()
                game.state = Duel.deal(*game.players, random.sample(CARDS, len(CARDS)))
                return await self.render(game)
            if action == "resign":
                async def resign(click):
                    async with game.lock:
                        if (not self.live(game) or menu.version != game.version
                                or clock.stopped is not None or clock.now() >= game.deadline):
                            return "Этот ход устарел."
                        game.state = game.state.resign(uid)
                        await self.advance(game)
                        return "Вы сдались."
                return await reply.send_message("Сдаться в этой партии?", view=Confirm(uid, resign), ephemeral=True)
            if uid != game.turn:
                return await reply.send_message("Сейчас ход соперника.", ephemeral=True)
            if action in ("hand", "back"):
                view = Menu(self, game)
                view.select([nextcord.SelectOption(label=f"{c.name} ({c.power})", value=c.id)
                             for c in game.state.hand(uid)])
                if action == "back":
                    return await reply.edit_message(content="🎴 Ваша рука, сэр.", view=view)
                return await reply.send_message("🎴 Ваша рука, сэр.", view=view, ephemeral=True)
            try:
                if action == "row":
                    preview = game.state.preview(uid, card)
                    view = Menu(self, game)
                    view.select([nextcord.SelectOption(label=f"{name} · {preview[key]:+} очк.", value=key)
                                 for key, name in ROWS.items()], card)
                    view.button("К картам", "back", nextcord.ButtonStyle.secondary)
                    return await reply.edit_message(content="Выберите ряд.", view=view)
                updated = game.state.play(uid, card, row)
            except ValueError as exc:
                return await reply.send_message(str(exc), ephemeral=True)
            await reply.defer()
            game.state = updated
            ok = await self.advance(game)
            text = "Карта разыграна." if ok else "Не удалось обновить доску. Партия закрыта."
            await interaction.edit_original_message(content=text, view=None)

    async def close_matching(self, predicate, reason):
        for game in set(self.games.values()):
            if predicate(game):
                async with game.lock:
                    if self.live(game):
                        await self.finish(game, reason)

    async def resume_games(self, seconds):
        if seconds > 60:
            await self.close_matching(lambda g: True, "Дуэль прервана из-за потери связи.")
            return
        for game in set(self.games.values()):
            async with game.lock:
                if self.live(game) and not game.pending:
                    try:
                        await game.message.edit(embed=self.create_embed(game, remaining=game.deadline - clock.now()))
                    except (nextcord.HTTPException, OSError):
                        await self.finish(game, "Не удалось восстановить доску. Дуэль закрыта.")

    @commands.Cog.listener()
    async def on_member_remove(self, member):
        await self.close_matching(lambda g: g.guild == member.guild.id and member.id in g.players,
                                  "Один из участников покинул сервер.")

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel):
        await self.close_matching(lambda g: g.channel_id == channel.id, "Канал удалён.")

    @commands.Cog.listener()
    async def on_guild_remove(self, guild):
        await self.close_matching(lambda g: g.guild == guild.id, "Сервер недоступен.")

    async def deleted(self, message_id):
        game = self.messages.get(message_id)
        if game:
            async with game.lock:
                self.cleanup(game)
                await forget(self.bot, game.game_id)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload):
        await self.deleted(payload.message_id)

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload):
        for mid in payload.message_ids:
            await self.deleted(mid)

    @nextcord.slash_command(name="deck-reset", contexts=GUILD, description="Сбросить партии DoF этого сервера",
                            default_member_permissions=nextcord.Permissions(administrator=True))
    async def deck_reset(self, interaction: nextcord.Interaction):
        guild = interaction.guild_id
        if not guild or not interaction.user.guild_permissions.administrator:
            return await interaction.response.send_message("Только для администраторов сервера.", ephemeral=True)
        selected = {g for g in self.games.values() if g.guild == guild}

        async def reset(click):
            current = self.bot.get_guild(guild) if self.bot else None
            member = current.get_member(click.user.id) if current else None
            if click.guild_id == guild:
                member = click.user
            if not member or not member.guild_permissions.administrator:
                return "Права администратора требуются и при подтверждении."
            await self.close_matching(selected.__contains__, "Партия закрыта администратором.")
            return "Выбранные столы DoF закрыты."

        await interaction.response.send_message(f"Закрыть столы и приглашения DoF ({len(selected)})?",
            view=Confirm(interaction.user.id, reset), ephemeral=True)


def setup(bot):
    bot.add_cog(DeckOfFates(bot))
