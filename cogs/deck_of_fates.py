import random
import asyncio
import logging
from config import INVITE_SECONDS, TURN_SECONDS, MAX_MISSES
from utils.embeds import PURPLE, footer_text

import nextcord
from nextcord.ext import commands
from nextcord import SlashOption

from utils.deck_data import CARDS


class FatesGame:
    def __init__(self, player1_id, player2_id):
        self.players = [player1_id, player2_id]

        self.boards = {
            player1_id: {"past": [], "present": [], "future": []},
            player2_id: {"past": [], "present": [], "future": []}
        }

        self.hands = {
            player1_id: [],
            player2_id: []
        }

        self.deck = list(CARDS.values())
        self.turn = player1_id

    def deal_cards(self):
        self.deck = list(CARDS.values())
        random.shuffle(self.deck)

        self.hands[self.players[0]] = self.deck[:5]
        self.hands[self.players[1]] = self.deck[5:10]

        self.deck = self.deck[10:]

    def play_card(self, player_id, card_id, row) -> bool:
        if player_id != self.turn or player_id not in self.hands:
            return False

        if row not in ("past", "present", "future"):
            return False

        card = next(
            (
                current_card
                for current_card in self.hands[player_id]
                if current_card["id"] == card_id
            ),
            None
        )

        if card is None:
            return False

        # Проверку на соответствие ряда убрали - можно класть куда угодно
        self.hands[player_id].remove(card)
        self.boards[player_id][row].append(card)

        return True

    def calculate_score(self, player_id) -> int:
        if player_id not in self.boards:
            return 0

        board = self.boards[player_id]
        score = 0

        if board["past"]:
            score += max(
                card["power"]
                for card in board["past"]
            )

        score += sum(
            card["power"]
            for card in board["present"]
        )

        if board["future"]:
            future_sum = sum(card["power"] for card in board["future"])
            future_count = len(board["future"])
            score += future_sum // future_count

        return score


class Session(FatesGame):
    def __init__(self, guild, first, second):
        super().__init__(first, second)
        self.guild = guild
        self.lock = asyncio.Lock()
        self.version = 0
        self.pending = True
        self.misses = dict.fromkeys(self.players, 0)
        self.timer = None
        self.message = None
        self.view = None

    def other(self, player):
        return self.players[1] if player == self.players[0] else self.players[0]


class Menu(nextcord.ui.View):
    """Each menu belongs to exactly one generation of a session."""
    def __init__(self, cog, game):
        super().__init__(timeout=TURN_SECONDS + 30)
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

    def live(self, game):
        return self.games.get((game.guild, game.players[0])) is game

    def cleanup(self, game):
        if game.timer:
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

    def pass_turn(self, game, player):
        another_player = (
            game.players[1]
            if player == game.players[0]
            else game.players[0]
        )

        if game.hands[another_player]:
            game.turn = another_player
        elif game.hands[player]:
            game.turn = player
        else:
            game.turn = another_player

    def create_embed(self, game):
        embed = nextcord.Embed(
            title="🔮 Deck of Fates (DoF)",
            description=(
                "Добро пожаловать на поле судьбы, господа.\n"
                "Каждая карта приближает вас к победе."
            ),
            color=PURPLE
        )

        row_names = {
            "past": "Прошлое",
            "present": "Настоящее",
            "future": "Будущее"
        }

        for i, player in enumerate(game.players, start=1):
            board = game.boards[player]
            lines = []

            for row, name in row_names.items():
                cards = board[row]
                cards_str = (
                    ", ".join(
                        f"{card['name']} ({card['power']})"
                        for card in cards
                    )
                    if cards else "Пусто"
                )
                lines.append(f"**{name}:** {cards_str}")

            score = game.calculate_score(player)

            # Исправлены упоминания: теперь они рендерятся корректно в value
            embed.add_field(
                name=f"👤 Игрок {i}",
                value=(
                    f"<@{player}>\n"
                    + "\n".join(lines)
                    + f"\n\n**Очки:** `{score}`"
                    + f"\n**Карт в руке:** `{len(game.hands[player])}`"
                ),
                inline=False
            )

        embed.add_field(
            name="🎴 Очередь хода",
            value=f"Сейчас ходит <@{game.turn}> · {TURN_SECONDS} сек.",
            inline=False
        )

        embed.set_footer(text=footer_text())
        return embed

    @nextcord.slash_command(name="deck-start", description="Предложить дуэль в Колоде Судьбы")
    async def deck_start(self, interaction: nextcord.Interaction,
                         opponent: nextcord.Member = SlashOption(description="Соперник")):
        if opponent.bot or opponent.id == interaction.user.id:
            return await interaction.response.send_message("Выберите другого игрока, сэр.", ephemeral=True)
        await self.invite(interaction, opponent.id)

    async def invite(self, interaction, opponent):
        guild, first = interaction.guild_id, interaction.user.id
        if not guild or any((guild, p) in self.games for p in (first, opponent)):
            return await interaction.response.send_message("Нужны два свободных игрока на сервере.", ephemeral=True)
        game = Session(guild, first, opponent)
        # Only the sender is reserved until the opponent consents.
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
                self.arm(game, INVITE_SECONDS)
            except BaseException:
                self.cleanup(game)
                raise

    def arm(self, game, delay):
        if game.timer:
            game.timer.cancel()
        loop = asyncio.get_running_loop()
        game.deadline = loop.time() + delay
        version = game.version
        game.timer = loop.call_at(game.deadline, lambda: loop.create_task(self.expire(game, version)))

    async def expire(self, game, version):
        async with game.lock:
            if not self.live(game) or game.version != version:
                return
            if game.pending:
                return await self.finish(game, "⌛ Приглашение истекло.")
            await self.advance(game, missed=True)

    async def finish(self, game, text, rematch=False):
        self.cleanup(game)
        view = Rematch(self, game.players) if rematch else None
        try:
            await game.message.edit(content=text, embed=None, view=view)
        except nextcord.HTTPException:
            logging.warning("Не удалось закрыть сообщение DoF", exc_info=True)

    async def advance(self, game, missed=False):
        player = game.turn
        game.misses[player] = game.misses[player] + 1 if missed else 0
        if game.misses[player] >= MAX_MISSES:
            return await self.finish(game, f"⌛ Два пропуска. Победил <@{game.other(player)}>!", True)
        if not any(game.hands.values()):
            a, b = game.players
            x, y = game.calculate_score(a), game.calculate_score(b)
            result = "Ничья!" if x == y else f"Победил <@{a if x > y else b}>!"
            return await self.finish(game, f"🎴 <@{a}> — {x} · <@{b}> — {y}. {result}", True)
        self.pass_turn(game, player)
        await self.render(game)

    async def render(self, game):
        game.version += 1
        game.view.stop()
        game.view = Menu(self, game)
        game.view.button("Сделать ход", "hand")
        game.view.button("Сдаться", "resign", nextcord.ButtonStyle.danger)
        try:
            await game.message.edit(content=None, embed=self.create_embed(game), view=game.view)
            self.arm(game, TURN_SECONDS)
        except nextcord.HTTPException:
            self.cleanup(game)
            logging.warning("Не удалось обновить стол DoF", exc_info=True)

    async def action(self, menu, interaction, action, card=None, row=None):
        game, uid = menu.game, interaction.user.id
        reply = interaction.response
        async with game.lock:
            if (not self.live(game) or menu.version != game.version or
                    interaction.guild_id != game.guild or uid not in game.players or
                    asyncio.get_running_loop().time() >= game.deadline):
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
                game.deal_cards()
                return await self.render(game)
            if action == "resign":
                await reply.defer()
                return await self.finish(game, f"🏳️ <@{uid}> сдаётся. Победил <@{game.other(uid)}>!", True)
            if uid != game.turn:
                return await reply.send_message("Сейчас ход соперника.", ephemeral=True)
            if action == "hand":
                view = Menu(self, game)
                view.select([nextcord.SelectOption(label=f"{c['name']} ({c['power']})", value=c["id"])
                             for c in game.hands[uid]])
                return await reply.send_message("🎴 Ваша рука, сэр.", view=view, ephemeral=True)
            if action == "row":
                view = Menu(self, game)
                view.select([nextcord.SelectOption(label=name, value=value) for name, value in
                             (("Прошлое", "past"), ("Настоящее", "present"), ("Будущее", "future"))], card)
                return await reply.edit_message(content="Выберите ряд.", view=view)
            if action == "play":
                await reply.defer()
                if game.play_card(uid, card, row):
                    await self.advance(game)
                    await interaction.edit_original_message(content="Карта разыграна.", view=None)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload):
        for game in set(self.games.values()):
            if game.message and game.message.id == payload.message_id:
                async with game.lock:
                    self.cleanup(game)

    @nextcord.slash_command(name="deck-reset", description="Сбросить партии DoF этого сервера",
                            default_member_permissions=nextcord.Permissions(administrator=True))
    async def deck_reset(self, interaction: nextcord.Interaction):
        guild = interaction.guild_id
        if not guild or not interaction.user.guild_permissions.administrator:
            return await interaction.response.send_message("Только для администраторов сервера.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        for game in set(self.games.values()):
            if game.guild == guild:
                async with game.lock:
                    if self.live(game):
                        await self.finish(game, "Партия закрыта администратором.")
        await interaction.followup.send("Столы DoF сервера очищены.", ephemeral=True)


def setup(bot):
    bot.add_cog(DeckOfFates(bot))
