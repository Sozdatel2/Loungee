import json
import secrets
import logging
import sqlite3

import nextcord
from nextcord.ext import commands

from lounge.discord.views import GUILD
from lounge.settings import MIN_BET, MAX_BET, SLOT_SECONDS
from lounge.discord.cooldowns import UserCooldown
from lounge.services.economy import settle
from lounge.games.slots import SYMBOLS
from lounge.discord.embeds import GOLD, footer_text


class Repeat(nextcord.ui.View):
    def __init__(self, casino, player, bet):
        super().__init__(timeout=120)
        self.casino, self.player, self.bet = casino, player, bet
        self.children[0].label = f"Повторить за {bet} фишек"

    @nextcord.ui.button(label="Повторить", style=nextcord.ButtonStyle.primary)
    async def repeat(self, button, interaction):
        if interaction.user.id != self.player:
            return await interaction.response.send_message("Используйте /slots, сэр.", ephemeral=True)
        await self.casino.spin(interaction, self.bet)


class Casino(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.cooldown = UserCooldown(SLOT_SECONDS)

    @nextcord.slash_command(name="slots", contexts=GUILD, description="Крутить барабаны (Слоты)")
    async def slots(self, interaction: nextcord.Interaction,
                    bet: int = nextcord.SlashOption(description="Ставка в фишках", default=10,
                                                   min_value=MIN_BET, max_value=MAX_BET)):
        await self.spin(interaction, bet)

    async def spin(self, interaction, bet):
        if not interaction.guild_id:
            return await interaction.response.send_message("Игра доступна на сервере.", ephemeral=True)
        if not await self.cooldown.allow(interaction, "slots"):
            return
        reels = [secrets.choice(SYMBOLS) for _ in range(3)]
        player = interaction.user.id
        event = getattr(interaction, "id", None) or interaction.message.id
        await interaction.response.defer()
        try:
            receipt = await settle(interaction.guild_id, player, bet, reels, event)
        except ValueError as exc:
            return await interaction.followup.send(str(exc), ephemeral=True)
        except (sqlite3.Error, TimeoutError):
            logging.exception("Ошибка расчёта ставки %s", event)
            return await interaction.followup.send("Расчёт не подтверждён. Проверьте /profile.", ephemeral=True)
        bet, balance = receipt["bet"], receipt["balance_after"]
        reels = json.loads(receipt["reels"])
        gross = bet * receipt["multiplier"]
        embed = nextcord.Embed(title="🎰 Джентльменское казино", color=GOLD,
            description=f"<@{player}> • {' | '.join(reels)}\nСтавка **{bet}** · Выплата **{gross}**")
        embed.add_field(name="Итог", value=f"{gross - bet:+} фишек")
        embed.add_field(name="Баланс", value=str(balance))
        embed.set_footer(text=footer_text())
        await interaction.followup.send(embed=embed, view=Repeat(self, player, bet))


def setup(bot):
    bot.add_cog(Casino(bot))
