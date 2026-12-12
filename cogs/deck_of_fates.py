import random
import asyncio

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


class RowSelect(nextcord.ui.Select):
    def __init__(self, parent, player, card_id):
        self.parent = parent
        self.player = player
        self.card_id = card_id

        # Возвращаем все 3 варианта ряда
        options = [
            nextcord.SelectOption(label="Прошлое", value="past", emoji="⏳"),
            nextcord.SelectOption(label="Настоящее", value="present", emoji="⚔️"),
            nextcord.SelectOption(label="Будущее", value="future", emoji="🔮")
        ]

        super().__init__(
            custom_id=f"row_select_{card_id}_{player}",
            placeholder="Выберите ряд для карты...",
            options=options,
            min_values=1,
            max_values=1
        )

    async def callback(self, interaction: nextcord.Interaction):
        game = self.parent.game
        player = interaction.user.id

        if player != self.player:
            await interaction.response.send_message("Это не Ваш ход, сэр.", ephemeral=True)
            return

        if game.turn != player:
            await interaction.response.edit_message(content="❌ Время Вашего хода истекло, сэр.", view=None)
            return

        if not any(card["id"] == self.card_id for card in game.hands[player]):
            await interaction.response.edit_message(content="❌ Эта карта больше недоступна.", view=None)
            return

        row = self.values[0]
        success = game.play_card(player, self.card_id, row)

        if not success:
            await interaction.response.edit_message(content="❌ Не удалось разыграть эту карту, сэр.", view=None)
            return

        self.parent.cog.pass_turn(game, player)

        await interaction.response.edit_message(content="✅ Карта успешно разыграна, сэр.", view=None)
        await self.parent.cog.update_game(game)


class CardSelect(nextcord.ui.Select):
    def __init__(self, parent, player):
        self.parent = parent
        self.player = player
        hand = parent.game.hands[player]

        options = [
            nextcord.SelectOption(
                label=f"{card['name']} ({card['power']})",
                value=card["id"],
                description=f"Ряд карты: {card['row']}"
            )
            for card in hand
        ]

        super().__init__(
            custom_id=f"card_select_{player}_{len(hand)}",
            placeholder="Выберите карту из своей руки...",
            options=options,
            min_values=1,
            max_values=1
        )

    async def callback(self, interaction: nextcord.Interaction):
        game = self.parent.game

        if interaction.user.id != self.player:
            await interaction.response.send_message("Это не Ваша рука, сэр.", ephemeral=True)
            return

        if game.turn != self.player:
            await interaction.response.edit_message(content="❌ Сейчас уже не Ваш ход, сэр.", view=None)
            return

        card_id = self.values[0]

        if not any(card["id"] == card_id for card in game.hands[self.player]):
            await interaction.response.edit_message(content="❌ Эта карта больше недоступна.", view=None)
            return

        # Убрали передачу card_row, так как ряд теперь выбирается свободно
        row_view = RowSelectView(self.parent.cog, game, self.player, card_id)

        await interaction.response.edit_message(content="🎴 Теперь выберите, куда отправить карту:", view=row_view)


class PassButton(nextcord.ui.Button):
    def __init__(self, parent):
        self.parent = parent

        super().__init__(
            label="Пас",
            emoji="⏭️",
            style=nextcord.ButtonStyle.secondary,
            custom_id="pass_turn_btn"
        )

    async def callback(self, interaction: nextcord.Interaction):
        game = self.parent.game
        player = interaction.user.id

        if player not in game.players:
            await interaction.response.send_message("Вы не участвуете в этой партии.", ephemeral=True)
            return

        if player != game.turn:
            await interaction.response.send_message("Сейчас не Ваш ход, сэр.", ephemeral=True)
            return

        self.parent.cog.pass_turn(game, player)

        await interaction.response.edit_message(content="⏭️ Вы пропустили ход, сэр.", view=None)
        await self.parent.cog.update_game(game)


class RowSelectView(nextcord.ui.View):
    def __init__(self, cog, game, player, card_id):
        super().__init__(timeout=180)
        self.cog = cog
        self.game = game
        self.player = player

        self.add_item(RowSelect(self, player, card_id))
        self.add_item(PassButton(self))


class CardSelectView(nextcord.ui.View):
    def __init__(self, cog, game, player):
        super().__init__(timeout=180)
        self.cog = cog
        self.game = game
        self.player = player

        self.add_item(CardSelect(self, player))
        self.add_item(PassButton(self))


class TurnView(nextcord.ui.View):
    def __init__(self, cog, game):
        super().__init__(timeout=None)
        self.cog = cog
        self.game = game

    @nextcord.ui.button(
        label="Сделать ход",
        emoji="🎴",
        style=nextcord.ButtonStyle.primary,
        custom_id="make_move_btn"
    )
    async def make_move(self, button: nextcord.ui.Button, interaction: nextcord.Interaction):
        player = interaction.user.id

        if player not in self.game.players:
            await interaction.response.send_message("Вы не участвуете в этой партии.", ephemeral=True)
            return

        if player != self.game.turn:
            await interaction.response.send_message("Сейчас очередь другого игрока, сэр.", ephemeral=True)
            return

        if not self.game.hands[player]:
            await interaction.response.send_message("У Вас больше нет карт, сэр.", ephemeral=True)
            return

        menu = CardSelectView(self.cog, self.game, player)
        await interaction.response.send_message("🎴 Ваш ход, сэр. Выберите карту:", view=menu, ephemeral=True)


class DeckOfFates(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.GOLD = 0xC5A028
        self.games = {}
        self.game_locks = {}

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
            color=self.GOLD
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
            value=f"Сейчас ходит: <@{game.turn}>",
            inline=False
        )

        embed.set_footer(text="Deck of Fates • Судьба любит смелых")
        return embed

    async def update_game(self, game):
        message = self.games.get(game.players[0])

        if message is None:
            return

        if all(not game.hands[p] for p in game.players):
            await self.end_game(game, message)
            return

        try:
            await message.edit(
                embed=self.create_embed(game),
                view=TurnView(self, game)
            )
        except nextcord.NotFound:
            # Если сообщение удалили - чистим память
            self.end_game_cleanup(game)

    def end_game_cleanup(self, game):
        for p in game.players:
            self.games.pop(p, None)
            self.game_locks.pop(p, None)

    async def end_game(self, game, message):
        p1, p2 = game.players
        s1 = game.calculate_score(p1)
        s2 = game.calculate_score(p2)

        if s1 > s2:
            result = f"🏆 Победитель: <@{p1}>!"
        elif s2 > s1:
            result = f"🏆 Победитель: <@{p2}>!"
        else:
            result = "🤝 Ничья! Судьба не выбрала фаворита."

        embed = nextcord.Embed(
            title="👑 Игра завершена",
            description=(
                f"{result}\n\n"
                f"**<@{p1}>:** `{s1}` очков\n"
                f"**<@{p2}>:** `{s2}` очков\n\n"
                "Карты раскрыты. Судьба вынесла свой вердикт."
            ),
            color=self.GOLD
        )
        embed.set_footer(text="Deck of Fates • До следующей встречи, господа.")

        try:
            await message.edit(embed=embed, view=None)
        except nextcord.NotFound:
            pass

        self.end_game_cleanup(game)

    @nextcord.slash_command(
        name="deck-start",
        description="Начать партию в Колоду Судьбы"
    )
    async def deck_start(
        self,
        interaction: nextcord.Interaction,
        opponent: nextcord.Member = SlashOption(description="Игрок, с которым Вы хотите сыграть")
    ):
        p1 = interaction.user.id
        p2 = opponent.id

        if p1 == p2 or opponent.bot:
            await interaction.response.send_message("Нельзя играть с самим собой или ботом, сэр.", ephemeral=True)
            return

        # Сносим старые зависшие игры, если они есть
        if p1 in self.games:
            del self.games[p1]
        if p2 in self.games:
            del self.games[p2]

        game = FatesGame(p1, p2)
        game.deal_cards()

        self.game_locks[p1] = asyncio.Lock()
        self.game_locks[p2] = self.game_locks[p1]

        embed = self.create_embed(game)

        await interaction.response.send_message(embed=embed, view=TurnView(self, game))

        message = await interaction.original_message()

        self.games[p1] = message
        self.games[p2] = message

        await interaction.followup.send(
            "🎴 Ваш ход, сэр. Выберите карту:",
            view=CardSelectView(self, game, p1),
            ephemeral=True
        )

    @nextcord.slash_command(name="deck-reset", description="Сбросить все зависшие игры (только админы)")
    @commands.has_permissions(administrator=True)
    async def deck_reset(self, interaction: nextcord.Interaction):
        self.games.clear()
        self.game_locks.clear()
        await interaction.response.send_message("✅ Все зависшие партии в памяти бота очищены.", ephemeral=True)


def setup(bot):
    bot.add_cog(DeckOfFates(bot))
