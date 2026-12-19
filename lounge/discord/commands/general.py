import json
import os
from datetime import UTC, datetime, timedelta

import nextcord
from nextcord import Interaction
from nextcord.ext import commands

from lounge.storage import db
from lounge.services.economy import level_info
from lounge.discord.views import GUILD, Entrance, PersonalView, Tables, Transactions
from lounge.discord.embeds import base_embed, send_banner
from lounge.settings import VERSION, CHIPS_WIN, CHIPS_LOSE, BOT_INVITE_URL


class Receipt(PersonalView):
    def __init__(self, owner, guild):
        super().__init__(owner)
        self.guild = guild

    @nextcord.ui.button(label="Последний чек слотов", emoji="🧾")
    async def show(self, button, interaction):
        await interaction.response.defer(ephemeral=True)
        r = await db.slot_receipt(self.guild, self.owner)
        text = "Вы пока не играли в слоты после обновления."
        if r:
            text = (f"{r['created_at']} UTC · {' | '.join(json.loads(r['reels']))}\n"
                    f"Ставка {r['bet']} · Выплата {r['bet'] * r['multiplier']} · Баланс {r['balance_after']}")
        await interaction.followup.send(text, ephemeral=True)


class Lobby(commands.Cog):
    """Общее лобби — приветствие, help, инфо, профиль, топ."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @nextcord.slash_command(name="lounge", description="Кто такой Lounge?")
    async def lounge(self, interaction: Interaction):
        guild_name = interaction.guild.name if interaction.guild else "Lounge"
        embed = base_embed(
            title=f"🎩 Lounge • {VERSION}",
            description=(
                "*Good Games Only.*\n\n"
                "За каким столом встретимся сегодня, сэр?\n\n"
                "**Мафия** · 4–15 игроков, роли придут в ЛС.\n"
                "**Колода Судеб** · дуэль для двоих.\n"
                "**Слоты** · от 1 фишки. Первая награда в `/daily`.\n"
                "**Бункер и Своя игра** · сбор участников."
            ),
            guild_name=guild_name,
        )
        if not interaction.guild:
            embed.add_field(name="Поиск стола", value="Откройте /active на сервере.")
        view = Entrance(self, interaction.guild, BOT_INVITE_URL)
        await send_banner(interaction, embed, "Lounge.png", view=view)

    @nextcord.slash_command(name="help", description="Справка по категориям команд Lounge")
    async def help_command(self, interaction: Interaction,
                           category: str = nextcord.SlashOption(name="категория", required=False,
                                                                 min_length=1, max_length=32)):
        aliases = {
            "общие": "general", "general": "general", "основное": "general",
            "игры": "games", "games": "games", "game": "games",
            "профиль": "profile", "profile": "profile", "статистика": "profile",
            "поддержка": "support", "support": "support",
            "разработчик": "developer", "developer": "developer", "dev": "developer",
        }
        selected = aliases.get(category.strip().casefold()) if category else None
        guild_name = interaction.guild.name if interaction.guild else "Lounge"
        if category and selected is None:
            return await interaction.response.send_message(
                "Категория не найдена, сэр. Доступны: общие, игры, профиль, поддержка, разработчик.", ephemeral=True)
        if selected == "developer":
            await interaction.response.defer(ephemeral=True)
            try:
                owner = await self.bot.is_owner(interaction.user)
            except nextcord.HTTPException:
                owner = False
            if not owner:
                return await interaction.followup.send("Эта категория доступна только создателю бота, сэр.", ephemeral=True)
            embed = base_embed(title="🛠 Справка · Разработчик", description=(
                "Ответы приходят в ЛС. `L.health`, `L.stats`, `L.sessions` — диагностика.\n\n"
                "`L.servers [страница]` — серверы бота и их ID.\n"
                "`L.get-sid Название сервера` — ID по полному названию.\n"
                "`L.get-inv ID` — существующее приглашение; боту нужны права на просмотр приглашений."),
                guild_name=guild_name)
            return await interaction.followup.send(embed=embed, ephemeral=True)
        sections = {
            "general": ("🎩 Общие", "`/lounge` — о боте и приглашение.\n`/help [категория]` — справка.\n`/ping` — задержка соединения."),
            "games": ("🎲 Игры", "`/game-start` — создать лобби.\n`/game-cancel` — отменить лобби или Мафию.\n"
                      "`/transfer-host` — передать ведение.\n`/active` — активные столы.\n`/rules [режим]` — правила игр.\n`/slots [ставка]` — казино.\n`/deck-start @игрок` — дуэль.\n`/deck-reset` — сброс DoF администратором сервера."),
            "profile": ("👤 Профиль", "`/profile [игрок]` — статистика, процент побед и фишки.\n`/top` — рейтинг сервера.\n`/daily` — награда дня.\n`/transactions` — личная история."),
            "support": ("💬 Поддержка", "`/support` — обратиться в поддержку и сообщить об ошибке."),
        }
        if selected:
            title, text = sections[selected]
            embed = base_embed(title=f"📖 Справка · {title}", description=text, guild_name=guild_name)
        else:
            embed = base_embed(title="📖 Справочник Lounge", description=(
                "Выберите категорию: `L.help игры` или `/help категория:игры`.\n"
                "Все публичные команды работают через `/`, **L.** и **l.**.\n"
                "Аргументы префиксных команд указываются после имени команды; приватные ответы приходят в ЛС."),
                guild_name=guild_name)
            for key, (title, text) in sections.items():
                embed.add_field(name=title, value=f"`L.help {key}`\n{text}", inline=False)
            embed.add_field(name="🛠 Разработчик", value="`L.help developer` — закрытая справка создателя.", inline=False)
        await send_banner(interaction, embed, "Rules.png")

    @nextcord.slash_command(name="rules", description="Правила игр Lounge")
    async def rules(self, interaction: Interaction,
                    mode: str = nextcord.SlashOption(name="режим", required=False, default="all",
                        choices={"Все режимы": "all", "Мафия Lite": "lite", "Мафия Full": "full", "Колода Судеб": "deck", "Слоты": "slots"})):
        await self.show_rules(interaction, mode)

    async def show_rules(self, interaction, mode, private=False):
        guild_name = interaction.guild.name if interaction.guild else "Lounge"
        embed = base_embed(title="🎭 Правила Мафии", guild_name=guild_name)
        if mode in ("all", "deck", "slots"):
            embed.title = "🎩 Правила Lounge"
            if mode != "slots":
                embed.add_field(name="🎴 Колода Судеб", inline=False, value=(
                    "По 5 карт. Прошлое — максимум, Настоящее — сумма, Будущее — среднее вниз. "
                    "Побеждает набравший больше очков. На ответ 60 с, на ход 90 с. "
                    "Два пропуска подряд одним игроком — поражение."))
            if mode != "deck":
                embed.add_field(name="🎰 Слоты", inline=False, value=(
                    "Ставка 1–1 000, по умолчанию 10. Соседняя пара ×2, тройка ×8, иначе 0. "
                    "Выплата включает ставку. RTP 96%. Пауза 5 с."))
            if mode != "all":
                return await send_banner(interaction, embed, "Rules.png", ephemeral=private)
        embed.add_field(
            name="🎭 Режимы и роли",
            value=(
                "**Lite · 4–6 игроков:** мафия и мирные.\n"
                "**Full · 7–15 игроков:** мафия, мирные, комиссар и доктор.\n"
                "🎩 Мафия выбирает жертву ночью.\n"
                "👤 Мирные ищут мафию и голосуют днём.\n"
                "🕵️ Комиссар проверяет одного игрока за ночь.\n"
                "💉 Доктор лечит одного игрока; себя — не две ночи подряд."
            ),
            inline=False,
        )
        embed.add_field(
            name="📖 Как проходит партия",
            value=(
                "Роли приходят в ЛС — разрешите сообщения от бота.\n"
                "Ночь → обсуждение → тайное голосование. Ведущий может ускорить обсуждение.\n"
                "Мирные побеждают, когда мафии не осталось. Мафия — когда её живых "
                "участников не меньше, чем остальных живых игроков.\n"
                "Голос за себя считается воздержанием; при ничьей ночью и днём никто не выбывает. Два раунда без действий завершают игру без наград."
            ),
            inline=False,
        )
        embed.add_field(
            name="🪙 Награды за завершённую Мафию",
            value=(f"Победителям — **{CHIPS_WIN} фишек**, проигравшим — **{CHIPS_LOSE}**.\n"
                   "За победу +50 XP, при поражении +20 XP. При отмене награды не начисляются. Профиль и рейтинг отдельные на каждом сервере."),
            inline=False,
        )
        if mode == "lite":
            embed.title = "🎭 Правила · Мафия Lite"
            embed.set_field_at(0, name="🎭 Режим и роли", value=(
                "**4–6 игроков:** один мафиози, остальные — мирные.\n"
                "🎩 Мафия выбирает жертву ночью.\n👤 Мирные ищут мафию и голосуют днём."), inline=False)
        elif mode == "full":
            embed.title = "🎭 Правила · Мафия Full"
            first = embed.fields[0]
            embed.set_field_at(0, name=first.name, value=first.value.split("\n", 1)[1], inline=False)
        await send_banner(interaction, embed, "Rules.png", ephemeral=private)

    @nextcord.slash_command(name="support", description="Поддержка Lounge и обратная связь")
    async def support(self, interaction: Interaction):
        support_url = os.getenv("LOUNGE_SUPPORT_URL", "https://discord.gg/dArxQ8GV38")
        embed = base_embed(
            title="🎩 Поддержка Lounge",
            description=(f"[Обратиться в поддержку]({support_url})\n\n"
                         "Опишите, что делали, что ожидали и что произошло. "
                         "Добавьте время ошибки и скриншот, если он есть. "
                         "Токены и личную переписку присылать не нужно, сэр."),
            guild_name=interaction.guild.name if interaction.guild else "Lounge",
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @nextcord.slash_command(name="profile", contexts=GUILD, description="Карточка игрока")
    async def profile(
        self,
        interaction: Interaction,
        user: nextcord.Member = nextcord.SlashOption(
            name="игрок", description="Чей профиль", required=False
        ),
    ):
        await interaction.response.defer()
        target = user or interaction.user
        data = await db.profile(interaction.guild_id, target.id)
        row = dict(data) if data else {}
        level, title, xp = level_info(row.get("xp", 0))
        played, won = row.get("games_played", 0), row.get("games_won", 0)
        rate = f"{won / played:.1%}" if played else "—"
        embed = base_embed(title=f"🎩 Профиль · {target.display_name}",
                           description=f"**{title}** · Уровень {level} · {xp}/100 XP",
                           guild_name=interaction.guild.name)
        embed.set_thumbnail(url=target.display_avatar.url)
        embed.add_field(name="🪙 Фишки", value=str(row.get("chips", 0)))
        embed.add_field(name="Место в клубе", value=str(row.get("rank", "—")))
        embed.add_field(name="Мафия", value=f"{won} побед из {played} · {rate}", inline=False)
        embed.add_field(name="Колода Судеб", value=f"{row.get('wins', 0)} побед из {row.get('duels', 0)}", inline=False)
        kwargs = {"view": Receipt(target.id, interaction.guild_id)} if target.id == interaction.user.id else {}
        await interaction.followup.send(embed=embed, **kwargs)

    @nextcord.slash_command(name="daily", contexts=GUILD, description="Забрать ежедневную награду клуба")
    async def daily(self, interaction: Interaction):
        await interaction.response.defer(ephemeral=True)
        amount, day = await db.claim_daily(interaction.guild_id, interaction.user.id, interaction.user.display_name)
        tomorrow = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        reward = f"Получено **{amount} фишек** и **5 XP**." if amount else "Сегодня вы уже забрали награду."
        await interaction.followup.send(
            f"🎁 День {day}/7 · {reward}\nСледующая награда <t:{int(tomorrow.timestamp())}:R>. "
            "Пропуск дня сбрасывает серию.", ephemeral=True)

    @nextcord.slash_command(name="transactions", contexts=GUILD, description="Личная история фишек на сервере")
    async def transactions(self, interaction: Interaction):
        await interaction.response.defer(ephemeral=True)
        view = Transactions(interaction.user.id, interaction.guild)
        await interaction.followup.send(embed=await view.render(), ephemeral=True, view=view)

    @nextcord.slash_command(name="top", contexts=GUILD, description="Топ игроков по фишкам")
    async def top(self, interaction: Interaction):
        guild_name = interaction.guild.name if interaction.guild else "Lounge"
        await interaction.response.defer()
        rows = await db.get_top_players(interaction.guild_id, limit=10)

        if not rows:
            return await interaction.followup.send(
                embed=base_embed(
                    title="🏆 Топ игроков",
                    description="Пока никто не играл, сэр. Самое время открыть первый стол.",
                    guild_name=guild_name,
                )
            )

        medals = ["🥇", "🥈", "🥉"]
        lines = []
        for i, (user_id, username, chips, played, won) in enumerate(rows):
            prefix = medals[i] if i < 3 else f"`{i+1}.`"
            lines.append(
                f"{prefix} **{nextcord.utils.escape_markdown(username or str(user_id))[:100]}** — 🪙 {chips} "
                f"({won}🏆 / {played}🎲)"
            )

        embed = base_embed(
            title="🏆 Топ игроков",
            description="\n".join(lines),
            guild_name=guild_name,
        )
        await interaction.followup.send(embed=embed)

    @nextcord.slash_command(name="active", contexts=GUILD, description="Активные игры на сервере")
    async def active(self, interaction: Interaction):
        if not interaction.guild_id or not interaction.guild:
            return await interaction.response.send_message("Откройте список на сервере, сэр.", ephemeral=True)
        view = Tables(interaction.user.id, interaction.guild, self.bot)
        await interaction.response.send_message(embed=await view.render(), view=view, ephemeral=True)


def setup(bot):
    bot.add_cog(Lobby(bot))
