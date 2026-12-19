import asyncio
import time

import nextcord

from lounge.discord.embeds import base_embed
from lounge.services.manager import game_manager
from lounge.settings import GAME_NAMES
from lounge.storage import db

PAGE_SIZE = 8
GUILD = [nextcord.InteractionContextType.guild]


class PersonalView(nextcord.ui.View):
    def __init__(self, owner, timeout=120):
        super().__init__(timeout=timeout)
        self.owner = owner
        self.deadline = time.monotonic() + timeout

    async def interaction_check(self, interaction):
        if interaction.user.id == self.owner and time.monotonic() < self.deadline:
            return True
        await interaction.response.send_message("Эта кнопка недоступна, сэр.", ephemeral=True)
        return False


class Confirm(PersonalView):
    def __init__(self, owner, action, reason=False):
        super().__init__(owner, 30)
        self.action = action
        self.reason = "Решение администрации."
        if reason:
            choices = (self.reason, "Нарушение правил.", "Технический сбой.", "Игроки покинули стол.")
            selector = nextcord.ui.Select(options=[nextcord.SelectOption(label=c) for c in choices],
                                          placeholder="Причина отмены")

            async def choose(interaction):
                if selector.values[0] in choices:
                    self.reason = selector.values[0]
                await interaction.response.edit_message(content=f"Закрыть стол? {self.reason}", view=self)

            selector.callback = choose
            self.add_item(selector)

    @nextcord.ui.button(label="Подтвердить", style=nextcord.ButtonStyle.danger)
    async def confirm(self, button, interaction):
        if self.is_finished() or not await self.interaction_check(interaction):
            return
        self.stop()
        await interaction.response.defer()
        text = await self.action(interaction)
        await interaction.edit_original_message(content=text, view=None)

    @nextcord.ui.button(label="Отмена")
    async def cancel(self, button, interaction):
        self.stop()
        await interaction.response.edit_message(content="Действие отменено.", view=None)


class Pages(PersonalView):
    def __init__(self, owner, guild):
        super().__init__(owner)
        self.guild = guild
        self.page = 0
        self.lock = asyncio.Lock()

    async def render(self):
        title, lines = await self.rows()
        self.previous.disabled = self.page == 0
        self.forward.disabled = len(lines) <= PAGE_SIZE
        return base_embed(title=f"{title} · {self.page+1}", description="\n".join(lines[:PAGE_SIZE]),
                          guild_name=self.guild.name)

    async def move(self, interaction, step):
        await interaction.response.defer()
        async with self.lock:
            self.page = max(0, self.page + step)
            await interaction.edit_original_message(embed=await self.render(), view=self)

    @nextcord.ui.button(label="Назад")
    async def previous(self, button, interaction):
        await self.move(interaction, -1)

    @nextcord.ui.button(label="Далее")
    async def forward(self, button, interaction):
        await self.move(interaction, 1)


class Transactions(Pages):
    async def rows(self):
        rows = await db.history(self.guild.id, self.owner, self.page * PAGE_SIZE, PAGE_SIZE + 1)
        labels = {**GAME_NAMES, "slots": "Слоты", "daily": "Ежедневная награда", "adjustment": "Изменение баланса"}
        lines = [f"**{labels.get(r['reason'], 'Партия')}** · {r['amount']:+} → {r['balance_after']} 🪙\n"
                 f"{r['created_at']} UTC" for r in rows]
        return "🧾 Мои операции", lines or ["Операций пока нет. Первая награда ждёт в /daily."]


def can_view(guild, channel_id, member):
    channel = guild.get_channel_or_thread(channel_id)
    if not channel or not member or channel.guild.id != guild.id:
        return False
    if isinstance(channel, nextcord.Thread) and (channel.is_private() or not channel.parent):
        return False
    return channel.permissions_for(member).view_channel


class Tables(Pages):
    def __init__(self, owner, guild, bot):
        super().__init__(owner, guild)
        self.bot = bot

    async def rows(self):
        guild = self.bot.get_guild(self.guild.id)
        if guild is None:
            return "🎩 Активные игры", ["Сервер недоступен."]
        member = guild.get_member(self.owner)
        tables = {g.channel_id: g for g in game_manager.list_active(guild.id)}
        mafia = self.bot.get_cog("Mafia")
        if mafia:
            tables.update((cid, g) for cid, g in mafia.games.items() if g.guild_id == guild.id)
        states = {"lobby": "Сбор игроков", "starting": "Запуск", "setup": "Подготовка", "night": "Ночь",
                  "day": "Обсуждение", "vote": "Голосование", "resolving": "Итоги ночи",
                  "resolving_vote": "Итоги голосования", "ended": "Завершение"}
        lines = []
        for cid, game in tables.items():
            if can_view(guild, cid, member):
                kind = getattr(game, "game_type", None) or f"mafia_{game.mode}"
                state = getattr(game, "state", None) or game.phase
                lines.append(f"**{GAME_NAMES[kind]}** · <#{cid}> · {states.get(state, 'В игре')} · {len(game.players)} чел.")
        deck = self.bot.get_cog("DeckOfFates")
        if deck:
            for game in set(deck.games.values()):
                if game.guild == guild.id and not game.pending and can_view(guild, game.channel_id, member):
                    lines.append(f"**Колода Судеб** · <#{game.channel_id}> · Ход <@{game.turn}>")
        self.page = min(self.page, max(0, (len(lines) - 1) // PAGE_SIZE))
        return f"🎩 Активные игры ({len(lines)})", lines[self.page * PAGE_SIZE:] or ["Начните игру через /game-start."]


def playable(channel):
    if isinstance(channel, nextcord.Thread):
        if channel.is_private() or not channel.parent or channel.archived or channel.locked:
            return False
    elif not isinstance(channel, nextcord.TextChannel):
        return False
    me = channel.guild.me
    if not me:
        return False
    perms = channel.permissions_for(me)
    send = perms.send_messages_in_threads if isinstance(channel, nextcord.Thread) else perms.send_messages
    return perms.view_channel and send and perms.embed_links


class Entrance(nextcord.ui.View):
    def __init__(self, lobby, guild, invite):
        super().__init__(timeout=300)
        self.lobby = lobby
        if not guild:
            self.remove_item(self.tables)
        self.add_item(nextcord.ui.Button(label="Пригласить Lounge", url=invite))

    @nextcord.ui.button(label="Найти стол", style=nextcord.ButtonStyle.primary)
    async def tables(self, button, interaction):
        await self.lobby.active.callback(self.lobby, interaction)

    @nextcord.ui.button(label="Правила")
    async def rules(self, button, interaction):
        view = nextcord.ui.View(timeout=90)
        menu = nextcord.ui.Select(options=[nextcord.SelectOption(label=label, value=key)
            for key, label in (("lite", "Мафия Lite"), ("full", "Мафия Full"), ("deck", "Колода Судеб"), ("slots", "Слоты"))])

        async def select(click):
            embed = self.lobby.rules_embed(click.guild, click.data["values"][0])
            await click.response.edit_message(content=None, embed=embed, view=None)
            view.stop()

        menu.callback = select
        view.add_item(menu)
        await interaction.response.send_message("Выберите игру", view=view)
