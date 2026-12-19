"""Private diagnostics for the application owner (not server administrators)."""
import logging
import sqlite3
import time
from lounge.storage import db
from lounge.settings import VERSION
import nextcord
from nextcord import Interaction
from nextcord.ext import commands
from lounge.discord.embeds import base_embed
from lounge.discord.prefix import PrefixInteraction

log = logging.getLogger(__name__)


class Developer(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def _authorize(self, interaction: Interaction) -> bool:
        await interaction.response.defer(ephemeral=True)
        try:
            authorized = await self.bot.is_owner(interaction.user)
        except nextcord.HTTPException:
            log.warning("Не удалось проверить владельца приложения")
            authorized = False
        if not authorized:
            await interaction.followup.send("Эта команда доступна только создателю бота, сэр.", ephemeral=True)
        return authorized

    @commands.command(name="servers", help="Создателю: список серверов бота")
    @commands.is_owner()
    async def servers(self, interaction: commands.Context,
                      page: int = 1):
        interaction = PrefixInteraction(interaction)
        if not await self._authorize(interaction):
            return
        guilds = sorted(self.bot.guilds, key=lambda g: (g.name.casefold(), g.id))
        pages = max(1, (len(guilds) + 19) // 20)
        if page < 1 or page > pages:
            return await interaction.followup.send(f"Выберите страницу от 1 до {pages}, сэр.", ephemeral=True)
        lines = [f"• **{nextcord.utils.escape_markdown(g.name[:80])}** — `{g.id}`"
                 for g in guilds[(page - 1) * 20:page * 20]]
        embed = base_embed(title=f"🎩 Серверы Lounge · {len(guilds)}",
                           description=f"Страница {page}/{pages}\n\n" + ("\n".join(lines) or "Бот пока не состоит на серверах."))
        await interaction.followup.send(embed=embed, ephemeral=True,
                                        allowed_mentions=nextcord.AllowedMentions.none())

    @commands.command(name="get-sid", help="Создателю: ID сервера по названию")
    @commands.is_owner()
    async def get_sid(self, interaction: commands.Context,
                      *, name: str):
        interaction = PrefixInteraction(interaction)
        if not await self._authorize(interaction):
            return
        matches = [g for g in self.bot.guilds if g.name.casefold() == name.strip().casefold()]
        if not matches:
            return await interaction.followup.send("Сервер с таким названием не найден среди серверов бота, сэр.", ephemeral=True)
        lines = [f"• {nextcord.utils.escape_markdown(g.name[:80])} — `{g.id}`" for g in matches[:20]]
        text = "\n".join(lines)
        if len(matches) > 1:
            text = "Найдено несколько серверов с одинаковым названием:\n" + text
        if len(matches) > 20:
            text += "\nОстальные доступны через L.servers."
        await interaction.followup.send(embed=base_embed(title="🪪 ID сервера", description=text), ephemeral=True,
                                        allowed_mentions=nextcord.AllowedMentions.none())

    @commands.command(name="get-inv", help="Создателю: существующее приглашение сервера")
    @commands.is_owner()
    async def get_inv(self, interaction: commands.Context,
                      server_id: str):
        interaction = PrefixInteraction(interaction)
        if not await self._authorize(interaction):
            return
        try:
            guild = self.bot.get_guild(int(server_id))
        except ValueError:
            guild = None
        if guild is None:
            return await interaction.followup.send("Сервер не найден. Укажите ID сервера, где состоит бот, сэр.", ephemeral=True)
        try:
            if "VANITY_URL" in guild.features:
                vanity = await guild.vanity_invite()
                if vanity:
                    return await interaction.followup.send(vanity.url, ephemeral=True)
            invites = await guild.invites()
        except nextcord.Forbidden:
            return await interaction.followup.send(
                "Не хватает прав для просмотра приглашений. Боту нужно разрешение «Управлять сервером» на этом сервере.", ephemeral=True)
        except nextcord.HTTPException:
            return await interaction.followup.send("Discord не ответил на запрос приглашений. Попробуйте позже, сэр.", ephemeral=True)
        now = nextcord.utils.utcnow()
        usable = [invite for invite in invites
                  if (invite.expires_at is None or invite.expires_at > now)
                  and (not invite.max_uses or (invite.uses or 0) < invite.max_uses)]
        if not usable:
            return await interaction.followup.send(
                "Действующих приглашений не найдено. Новые ссылки автоматически не создаются, сэр.", ephemeral=True)
        await interaction.followup.send(usable[0].url, ephemeral=True)

    @commands.command(name="health")
    @commands.is_owner()
    async def health(self, ctx):
        i = PrefixInteraction(ctx)
        if not await self._authorize(i):
            return
        try:
            async with db.connection() as con:
                await db.one(con, "SELECT 1 FROM players LIMIT 1")
            status = "доступна"
        except sqlite3.Error:
            status = "нет связи"
        await i.followup.send(f"Lounge {VERSION} · запуск <t:{int(self.bot.started_at)}:R>\n"
                              f"SQLite — {status} · синхронизация — <t:{int(self.bot.synced_at)}:R>", ephemeral=True)

    @commands.command(name="stats")
    @commands.is_owner()
    async def stats(self, ctx):
        i = PrefixInteraction(ctx)
        if not await self._authorize(i):
            return
        started = time.monotonic()
        async with db.connection() as con:
            row = await db.one(con, """SELECT (SELECT count(*) FROM players), (SELECT count(*) FROM games),
                                (SELECT count(*) FROM sessions)""")
        await i.followup.send(f"Серверов {len(self.bot.guilds)} · профилей {row[0]} · партий {row[1]} · столов {row[2]}\n"
                              f"Discord {self.bot.latency * 1000:.0f} мс · SQLite {(time.monotonic()-started)*1000:.0f} мс",
                              ephemeral=True)

    @commands.command(name="sessions")
    @commands.is_owner()
    async def sessions(self, ctx, page: int = 1):
        i = PrefixInteraction(ctx)
        if not await self._authorize(i):
            return
        async with db.connection() as con:
            rows = await con.execute_fetchall("""SELECT s.*, g.id IS NOT NULL AS completed
                FROM sessions s LEFT JOIN games g USING(game_id)
                ORDER BY s.rowid LIMIT 15 OFFSET ?""", ((max(1, page) - 1) * 15,))
        lines = []
        for r in rows:
            state = "записана" if r["completed"] else "открыта"
            lines.append(f"{r['game_id']} · {r['kind']} · {state} · {r['channel_id']} · <t:{r['opened_at']}:R>")
        await i.followup.send("\n".join(lines) or "На этой странице столов нет.", ephemeral=True)


def setup(bot: commands.Bot):
    bot.add_cog(Developer(bot))
