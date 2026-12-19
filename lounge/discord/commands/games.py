import asyncio
import time
import logging
import nextcord
from nextcord import Interaction
from nextcord.ext import commands, tasks
from lounge.discord.views import GUILD, Confirm
from lounge.services.manager import game_manager
from lounge.services.sessions import clock, forget, track
from lounge.settings import GAME_NAMES
from lounge.discord.embeds import lobby_embed, error_embed, success_embed, lobby_timeout_embed


log = logging.getLogger(__name__)


LOBBY_TIMEOUT = 900
CHECK_INTERVAL = 60


def is_admin(member):
    return getattr(getattr(member, "guild_permissions", None), "administrator", False) is True


class LobbyView(nextcord.ui.View):
    def __init__(self, channel_id: int, host_id: int):
        super().__init__(timeout=None)
        self.channel_id = channel_id
        self.host_id = host_id
        self._bot = None
        game = self._game()
        self.game_id = game.game_id
        game.view = self
        for action in ("join", "leave", "start", "cancel"):
            getattr(self, action).custom_id = f"lobby:{self.game_id}:{action}"
        if game.game_type in ("custom", "bunker"):
            self.remove_item(self.start)

    def _game(self):
        return game_manager.get(self.channel_id)

    async def _validate_lobby(self, interaction: Interaction):
        game = self._game()
        parts = (interaction.data or {}).get("custom_id", "").split(":")
        if (game is None or game.game_id != self.game_id or len(parts) != 3
                or parts[1] != self.game_id):
            await interaction.response.send_message(
                "Это кнопки от старой игры, сэр", ephemeral=True
            )
            return None
        if clock.stopped is not None or game.is_expired():
            await interaction.response.send_message("Лобби недоступно или срок истёк.", ephemeral=True)
            return None
        if game.state != "lobby":
            await interaction.response.send_message(
                "Игра уже запускается или идёт", ephemeral=True
            )
            return None
        return game

    async def publish(self, interaction, game, text):
        await interaction.response.defer(ephemeral=True, with_message=True)
        async with game.lock:
            if self._game() is not game or game.state != "lobby":
                return await interaction.followup.send("Состав уже закрыт.", ephemeral=True)
            try:
                await interaction.message.edit(embed=self._update_embed())
            except (nextcord.HTTPException, OSError):
                if self._game() is game and game.state == "lobby":
                    game_manager.remove(game.channel_id)
                    await forget(self._bot, game.game_id)
                return await interaction.followup.send("Не удалось обновить лобби.", ephemeral=True)
        await interaction.followup.send(embed=success_embed(text), ephemeral=True)

    def _guild_name(self) -> str:
        if self._bot:
            ch = self._bot.get_channel(self.channel_id)
            if ch and ch.guild:
                return ch.guild.name
        return "Lounge"

    def _update_embed(self) -> nextcord.Embed:
        game = self._game()
        host_name = f"<@{game.host_id}>"
        players = [f"<@{pid}>" for pid in game.players]
        return lobby_embed(game.game_type, host_name, players, guild_name=self._guild_name())

    @nextcord.ui.button(label="Присоединиться", style=nextcord.ButtonStyle.success, emoji="✅")
    async def join(self, button: nextcord.ui.Button, interaction: Interaction):
        game = await self._validate_lobby(interaction)
        if game is None:
            return

        limits = {
            "mafia_lite": (4, 6),
            "mafia_full": (7, 15),
            "bunker": (4, 16),
        }
        _, max_p = limits.get(game.game_type, (2, 30))

        if len(game.players) >= max_p:
            return await interaction.response.send_message(
                embed=error_embed(f"Стол полон, сэр. Максимум {max_p}."), ephemeral=True
            )
        if not game.add_player(interaction.user.id):
            return await interaction.response.send_message(
                embed=error_embed("Вы уже за столом, сэр."), ephemeral=True
            )

        game.refresh_timer(LOBBY_TIMEOUT)
        await self.publish(interaction, game, "Вы присоединились к столу.")

    @nextcord.ui.button(label="Выйти", style=nextcord.ButtonStyle.secondary, emoji="🚪")
    async def leave(self, button: nextcord.ui.Button, interaction: Interaction):
        game = await self._validate_lobby(interaction)
        if game is None:
            return
        if interaction.user.id == game.host_id:
            return await interaction.response.send_message(
                embed=error_embed("Ведущий не может выйти. Отмените лобби, сэр."), ephemeral=True
            )
        if not game.remove_player(interaction.user.id):
            return await interaction.response.send_message(
                embed=error_embed("Вас нет за столом, сэр."), ephemeral=True
            )
        game.refresh_timer(LOBBY_TIMEOUT)
        await self.publish(interaction, game, "Вы покинули стол, сэр.")

    @nextcord.ui.button(label="Начать", style=nextcord.ButtonStyle.primary, emoji="▶️")
    async def start(self, button: nextcord.ui.Button, interaction: Interaction):
        game = await self._validate_lobby(interaction)
        if game is None:
            return
        if interaction.user.id != game.host_id:
            return await interaction.response.send_message(
                embed=error_embed("Только ведущий может начать."), ephemeral=True
            )

        n = len(game.players)
        mins = {"mafia_lite": 4, "mafia_full": 7, "bunker": 4}
        min_p = mins.get(game.game_type, 2)

        if n < min_p:
            return await interaction.response.send_message(
                embed=error_embed(
                    f"Мало игроков, сэр. Для **{GAME_NAMES.get(game.game_type, game.game_type)}** минимум **{min_p}**, у вас **{n}**."
                ),
                ephemeral=True,
            )

        if game.game_type in ("mafia_lite", "mafia_full"):
            mafia_cog = self._bot.get_cog("Mafia") if self._bot else None
            if not mafia_cog:
                return await interaction.response.send_message(
                    embed=error_embed("Мафия сейчас недоступна, сэр. Сообщите администратору."), ephemeral=True
                )

            mode = "lite" if game.game_type == "mafia_lite" else "full"
            players = list(game.players)

            game.state = "starting"
            try:
                await interaction.response.send_message(
                    embed=success_embed("🎭 Мафия начинается... роли разлетаются в ЛС.")
                )
                if self._game() is not game:
                    return
                await mafia_cog.start_game(interaction, mode=mode, players=players, game_id=game.game_id)
            except Exception:
                log.exception("Сбой запуска Мафии в канале %s", self.channel_id)
                mafia_cog.cancel_game(self.channel_id)
                raise
            finally:
                if self._game() is game:
                    game_manager.remove(self.channel_id)
                self.stop()
                if not mafia_cog.has_active_game(self.channel_id):
                    await forget(self._bot, game.game_id)
                try:
                    await interaction.message.edit(view=None)
                except nextcord.HTTPException:
                    log.warning("Не удалось убрать кнопки лобби %s", self.game_id)
            return

        await interaction.response.send_message("Здесь доступен только сбор игроков.", ephemeral=True)

    @nextcord.ui.button(label="Отменить", style=nextcord.ButtonStyle.danger, emoji="✖️")
    async def cancel(self, button: nextcord.ui.Button, interaction: Interaction):
        game = await self._validate_lobby(interaction)
        if game is None:
            return
        if interaction.user.id != game.host_id:
            return await interaction.response.send_message(
                embed=error_embed("Только ведущий может отменить."), ephemeral=True
            )
        game_manager.remove(self.channel_id)
        await interaction.response.send_message("Лобби закрыто.", ephemeral=True)
        await forget(self._bot, game.game_id)
        async with game.lock:
            await interaction.message.edit(embed=error_embed("Лобби отменено ведущим."), view=None)


class Games(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._lobby_watcher.start()

    def cog_unload(self):
        self._lobby_watcher.cancel()
        for game in game_manager.list_active():
            game_manager.remove(game.channel_id)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload):
        game = game_manager.get(payload.channel_id)
        if game and game.state == "lobby" and game.message_id == payload.message_id:
            game_manager.remove(payload.channel_id)
            await forget(self.bot, game.game_id)

    async def close_lobby(self, game, reason):
        if game_manager.get(game.channel_id) is not game or game.state != "lobby":
            return
        game_manager.remove(game.channel_id)
        await forget(self.bot, game.game_id)
        channel = self.bot.get_channel(game.channel_id)
        if channel and game.message_id:
            try:
                async with game.lock:
                    await channel.get_partial_message(game.message_id).edit(embed=error_embed(reason), view=None)
            except (nextcord.HTTPException, OSError):
                log.warning("Не удалось обновить лобби %s", game.game_id)

    async def resume_games(self, seconds):
        for game in game_manager.list_active():
            if seconds > 60:
                await self.close_lobby(game, "Лобби закрыто из-за потери связи.")
            elif game.expires_at:
                game.expires_at += seconds

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload):
        game = game_manager.get(payload.channel_id)
        if game and game.state == "lobby" and game.message_id in payload.message_ids:
            game_manager.remove(game.channel_id)
            await forget(self.bot, game.game_id)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel):
        game = game_manager.get(channel.id)
        if game:
            game_manager.remove(channel.id)
            await forget(self.bot, game.game_id)

    @commands.Cog.listener()
    async def on_guild_remove(self, guild):
        for game in game_manager.list_active(guild.id):
            game_manager.remove(game.channel_id)
            await forget(self.bot, game.game_id)

    @commands.Cog.listener()
    async def on_member_remove(self, member):
        for game in game_manager.list_active(member.guild.id):
            if game.state != "lobby" or not game.remove_player(member.id):
                continue
            if not game.players:
                await self.close_lobby(game, "За столом никого не осталось.")
                continue
            if member.id == game.host_id:
                game.host_id = game.players[0]
            channel = self.bot.get_channel(game.channel_id)
            if channel and game.message_id and game.view:
                try:
                    async with game.lock:
                        if game_manager.get(game.channel_id) is game:
                            await channel.get_partial_message(game.message_id).edit(embed=game.view._update_embed())
                except (nextcord.HTTPException, OSError):
                    await self.close_lobby(game, "Не удалось обновить состав стола.")


    @tasks.loop(seconds=CHECK_INTERVAL)
    async def _lobby_watcher(self):
        if clock.stopped is not None:
            return
        now = time.time()
        expired_lobbies = []
        for g in game_manager.list_active():
            if g.state == "lobby" and g.expires_at and now > g.expires_at:
                expired_lobbies.append(g)

        for g in expired_lobbies:
            # A previous Discord request may yield while this lobby is refreshed or replaced.
            if (game_manager.get(g.channel_id) is not g or g.state != "lobby"
                    or not g.is_expired()):
                continue
            game_manager.remove(g.channel_id)
            await forget(self.bot, g.game_id)

            channel = self.bot.get_channel(g.channel_id)
            if not channel:
                continue
            guild_name = channel.guild.name if channel.guild else "Lounge"
            try:
                if g.message_id:
                    msg = await channel.fetch_message(g.message_id)
                    await msg.edit(embed=lobby_timeout_embed(guild_name), view=None)
                else:
                    await channel.send(embed=lobby_timeout_embed(guild_name))
            except Exception:
                log.exception("Не удалось обновить истёкшее лобби %s", g.channel_id)

    @_lobby_watcher.before_loop
    async def _before_watcher(self):
        await self.bot.wait_until_ready()

    @nextcord.slash_command(name="game-start", contexts=GUILD, description="Создать лобби для настолки")
    async def game_start(
        self,
        interaction: Interaction,
        game: str = nextcord.SlashOption(
            name="игра",
            description="Тип игры",
            choices={
                "🎭 Мафия Lite (4-6)": "mafia_lite",
                "🎭 Мафия Full (7-15)": "mafia_full",
                "🏚️ Бункер (4-16) · в разработке": "bunker",
                "🎲 Кастом · в разработке": "custom",
            },
            required=True,
        ),
    ):
        if interaction.guild_id is None:
            return await interaction.response.send_message(
                "Создавайте лобби в текстовом канале сервера, сэр.", ephemeral=True
            )
        if game_manager.has_active(interaction.channel_id):
            return await interaction.response.send_message(
                embed=error_embed("В этом канале уже идёт лобби или игра."),
                ephemeral=True,
            )

        mafia_cog = self.bot.get_cog("Mafia")
        if mafia_cog and mafia_cog.has_active_game(interaction.channel_id):
            return await interaction.response.send_message(
                embed=error_embed("В этом канале уже идёт Мафия, сэр."),
                ephemeral=True,
            )

        g = game_manager.create(
            game_type=game,
            guild_id=interaction.guild_id,
            channel_id=interaction.channel_id,
            host_id=interaction.user.id,
        )
        g.refresh_timer(LOBBY_TIMEOUT)

        view = LobbyView(interaction.channel_id, interaction.user.id)
        view._bot = self.bot

        embed = lobby_embed(
            game,
            interaction.user.mention,
            [interaction.user.mention],
            guild_name=interaction.guild.name if interaction.guild else "Lounge",
        )
        try:
            await interaction.response.send_message(embed=embed, view=view)
            msg = await interaction.original_message()
            g.message_id = msg.id
            await track(self.bot, g.game_id, "lobby", g.guild_id, g.channel_id, msg.id)
            if game_manager.get(g.channel_id) is not g and g.state == "lobby":
                await forget(self.bot, g.game_id)
        except (Exception, asyncio.CancelledError):
            if game_manager.get(g.channel_id) is g:
                game_manager.remove(g.channel_id)
            view.stop()
            log.exception("Не удалось создать сообщение лобби в канале %s", g.channel_id)
            try:
                await interaction.delete_original_message()
            except nextcord.HTTPException:
                pass
            raise

    @nextcord.slash_command(name="game-cancel", contexts=GUILD, description="Отменить текущее лобби или Мафию")
    async def game_cancel(self, interaction: Interaction):
        game = game_manager.get(interaction.channel_id)
        mafia_cog = self.bot.get_cog("Mafia")
        mafia_game = mafia_cog.get_game(interaction.channel_id) if mafia_cog else None
        current = game or mafia_game
        if current and current.host_id != interaction.user.id and is_admin(interaction.user):
            async def close(click):
                guild = self.bot.get_guild(current.guild_id)
                member = guild.get_member(click.user.id) if guild else None
                if not is_admin(member):
                    return "Недостаточно прав."
                if game:
                    if game_manager.get(game.channel_id) is not game or game.state != "lobby":
                        return "Стол уже изменился."
                    await self.close_lobby(game, f"Лобби закрыто администратором. {confirmation.reason}")
                elif not await mafia_cog.close_table(current, f"Мафия отменена администратором без наград. {confirmation.reason}"):
                    return "Стол уже изменился."
                log.info("Отмена %s администратором %s", current.game_id, click.user.id)
                return "Стол закрыт."
            confirmation = Confirm(interaction.user.id, close, reason=True)
            return await interaction.response.send_message(
                "Закрыть этот стол без наград? Подтвердите в течение 30 секунд.",
                view=confirmation, ephemeral=True)
        if game is None and mafia_game is not None:
            if interaction.user.id != mafia_game.host_id:
                return await interaction.response.send_message(
                    embed=error_embed("Только ведущий может отменить."), ephemeral=True
                )
            if await mafia_cog.close_table(mafia_game):
                return await interaction.response.send_message(
                    embed=success_embed("Мафия отменена. Результаты и фишки не начисляются.")
                )
        if not game:
            return await interaction.response.send_message(
                embed=error_embed("В этом канале нет активной игры."), ephemeral=True
            )
        if interaction.user.id != game.host_id:
            return await interaction.response.send_message(
                embed=error_embed("Только ведущий может отменить."), ephemeral=True
            )
        if game.state == "starting":
            return await interaction.response.send_message(
                "Игра уже запускается или идёт", ephemeral=True
            )
        game_manager.remove(interaction.channel_id)
        await forget(self.bot, game.game_id)
        await interaction.response.send_message(embed=success_embed("Игра отменена."))
        if game.message_id:
            try:
                message = await interaction.channel.fetch_message(game.message_id)
                await message.edit(view=None)
            except nextcord.HTTPException:
                log.warning("Не удалось убрать кнопки отменённого лобби %s", game.game_id)

    async def _transfer_host(self, interaction: Interaction, member: nextcord.Member):
        if interaction.guild_id is None:
            return await interaction.response.send_message("Передавайте ведение в канале сервера, сэр.", ephemeral=True)
        lobby = game_manager.get(interaction.channel_id)
        mafia = self.bot.get_cog("Mafia")
        current = lobby or (mafia.get_game(interaction.channel_id) if mafia else None)
        if current is None:
            return await interaction.response.send_message("В этом канале нет активного лобби или партии, сэр.", ephemeral=True)
        if current.host_id != interaction.user.id:
            return await interaction.response.send_message("Только ведущий может передать ведение, сэр.", ephemeral=True)
        if ((lobby is not None and (lobby.state == "starting" or lobby.is_expired()))
                or getattr(current, "phase", None) in ("setup", "ended", "cancelled")):
            return await interaction.response.send_message("Сейчас передать ведение нельзя. Дождитесь запуска партии, сэр.", ephemeral=True)
        if member.bot or member.id not in current.players:
            return await interaction.response.send_message("Выберите участника этой игры, сэр. Бот не может быть ведущим.", ephemeral=True)
        if member.id == current.host_id:
            return await interaction.response.send_message("Вы уже ведущий, сэр.", ephemeral=True)
        current.host_id = member.id
        await interaction.response.send_message(
            embed=success_embed(f"🎩 Новый ведущий — {member.mention}. Приятной партии, господа."),
            allowed_mentions=nextcord.AllowedMentions.none(),
        )
        if lobby and lobby.message_id:
            try:
                async with lobby.lock:
                    if game_manager.get(lobby.channel_id) is not lobby:
                        return
                    message = await interaction.channel.fetch_message(lobby.message_id)
                    embed = lobby_embed(lobby.game_type, f"<@{lobby.host_id}>",
                                        [f"<@{uid}>" for uid in lobby.players],
                                        guild_name=interaction.guild.name)
                    await message.edit(embed=embed)
            except nextcord.HTTPException:
                log.warning("Ведущий изменён, но не удалось обновить лобби %s", lobby.game_id)

    @nextcord.slash_command(name="transfer-host", contexts=GUILD, description="Передать ведение участнику текущей игры")
    async def transfer_host(self, interaction: Interaction,
                            member: nextcord.Member = nextcord.SlashOption(name="участник", description="Новый ведущий")):
        await self._transfer_host(interaction, member)


def setup(bot: commands.Bot):
    bot.add_cog(Games(bot))
