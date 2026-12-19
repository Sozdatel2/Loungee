import time
import logging
import asyncio
import nextcord
from nextcord import Interaction
from nextcord.ext import commands
from lounge.services.sessions import clock, interrupted, forget
from lounge.storage.db import init_db
from lounge.discord.embeds import footer_text
from lounge.discord.prefix import register_prefix, PrefixInteraction
from lounge.discord.cooldowns import UserCooldown
from lounge.discord.views import playable

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] [%(name)s]: %(message)s",
    datefmt="%H:%M:%S",
)
logging.Formatter.converter = time.gmtime
log = logging.getLogger("Lounge")

class Lounge(commands.Bot):
    def __init__(self):
        intents = nextcord.Intents.default()
        intents.message_content = True
        intents.members = True
        super().__init__(command_prefix=("L.", "l."), intents=intents, help_command=None,
                         rollout_delete_unknown=False, allowed_mentions=nextcord.AllowedMentions.none())
        self.command_cooldown = UserCooldown()
        self.add_application_command_check(self._slash_cooldown)
        self.add_check(self._prefix_cooldown)

    async def start(self, token: str, *, reconnect=True):
        await prepare(self)
        await super().start(token, reconnect=reconnect)

    async def _slash_cooldown(self, interaction):
        if interaction.application_command.name == "slots":  # shared with repeat buttons inside Casino
            return True
        return await self.command_cooldown.allow(interaction)

    async def _prefix_cooldown(self, ctx):
        if getattr(ctx.command, "_slash_source", None) is not None:
            return True  # The common slash check charges bridged commands exactly once.
        return await self.command_cooldown.allow(PrefixInteraction(ctx))

    def add_application_command(self, command, **kwargs):
        super().add_application_command(command, **kwargs)
        if hasattr(self, "all_commands"):
            register_prefix(self, command)

    def remove_cog(self, name):
        cog = self.get_cog(name)
        if cog is None:
            return super().remove_cog(name)
        for command in list(self.commands):
            source = getattr(command, "_slash_source", None)
            if source is not None and source.parent_cog is cog:
                self.remove_command(command.name)
        return super().remove_cog(name)


bot = Lounge()

bot.track_sessions = True
bot.started_at = time.time()
_initialized = False
_prepared = False
_recovered = False
_initialization_lock = asyncio.Lock()
_recovery_lock = asyncio.Lock()
EXPECTED = {"lounge", "help", "support", "rules", "ping", "profile", "top", "active", "daily",
            "transactions", "game-start", "game-cancel", "transfer-host", "slots", "deck-start", "deck-reset"}


async def prepare(client):
    global _prepared
    if not _prepared:
        await init_db(create=False)
        for name in ("general", "games", "mafia", "developer", "casino", "deck_of_fates"):
            extension = f"lounge.discord.commands.{name}"
            if extension not in client.extensions:
                client.load_extension(extension)
        _prepared = True
    client.add_all_application_commands()
    names = {cmd.name for cmd in client.get_application_commands(rollout=True)}
    if names != EXPECTED or not names <= set(client.all_commands):
        raise RuntimeError(f"Неполный набор команд: {EXPECTED ^ names}")


async def initialize_bot(*, reconnect=False):
    global _initialized
    async with _initialization_lock:
        if _initialized and not reconnect:
            return
        _initialized = False
        await prepare(bot)
        for attempt in range(3):
            try:
                await bot.sync_application_commands(delete_unknown=False)
                break
            except (nextcord.HTTPException, OSError):
                if attempt == 2:
                    raise
                await asyncio.sleep(2 ** attempt)
        bot.synced_at = time.time()
        _initialized = True
        log.info("Синхронизировано команд: %d", len(EXPECTED))


@bot.event
async def on_connect():
    try:
        await initialize_bot(reconnect=True)
    except Exception:
        log.exception("Не удалось запустить Lounge")
        await bot.close()


@bot.event
async def on_disconnect():
    if _recovered:
        clock.pause()


@bot.event
async def on_resumed():
    async with _recovery_lock:
        if clock.stopped is None:
            return
        elapsed = time.monotonic() - clock.stopped
        try:
            for cog in tuple(bot.cogs.values()):
                if hasattr(cog, "resume_games"):
                    await cog.resume_games(elapsed)
        finally:
            clock.resume()


async def recover():
    global _recovered
    async with _recovery_lock:
        if _recovered:
            return
        for row in await interrupted():
            channel = bot.get_channel(row["channel_id"])
            if not channel or channel.guild.id != row["guild_id"]:
                log.warning("Канал стола %s недоступен", row["game_id"])
                continue
            text = "Игра прервана перезапуском Lounge. Результат не засчитан."
            if row["completed"]:
                if row["kind"] == "deck":
                    result = f"Победил <@{row['winner_id']}>." if row["winner_id"] else "Ничья."
                else:
                    result = "Победила мафия." if row["winning_side"] == "mafia" else "Победили мирные."
                text = f"{result} Итог записан до перезапуска. Проверьте /profile."
            try:
                if row["message_id"]:
                    await channel.get_partial_message(row["message_id"]).edit(
                        content=text, embed=None, view=None, allowed_mentions=nextcord.AllowedMentions.none())
                else:
                    await channel.send(text)
            except (nextcord.NotFound, nextcord.Forbidden):
                pass
            except (nextcord.HTTPException, OSError):
                log.warning("Нет подтверждения доставки для %s", row["game_id"])
                if row["message_id"]:
                    continue
            await forget(bot, row["game_id"])
        _recovered = True


@bot.application_command_check
async def require_initialization(interaction: Interaction):
    if not _initialized or not _recovered or clock.stopped is not None:
        await interaction.response.send_message(
            "🎩 Lounge ещё готовится к приёму гостей. Попробуйте чуть позже, сэр.",
            ephemeral=True,
        )
        return False
    name = getattr(getattr(interaction, "application_command", None), "name", None)
    if name in {"game-start", "deck-start", "slots"} and not playable(interaction.channel):
        await interaction.response.send_message("Откройте текстовый канал сервера или публичную ветку, "
                                                "где Lounge может отправлять сообщения и эмбеды.", ephemeral=True)
        return False
    return True


@bot.check
async def prefix_ready(ctx):
    if not _initialized or not _recovered or clock.stopped is not None:
        ctx._lounge_response_sent = True
        await ctx.send("🎩 Lounge ещё готовится к приёму гостей. Попробуйте чуть позже, сэр.")
        return False
    return True


@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, commands.NotOwner):
        await ctx.send("Эта команда доступна только создателю бота, сэр.")
    elif isinstance(error, commands.UserInputError):
        await ctx.send(f"Не удалось разобрать аргументы. Посмотрите L.help, сэр. {str(error)[:300]}",
                       allowed_mentions=nextcord.AllowedMentions.none())
    elif isinstance(error, commands.CheckFailure):
        if not getattr(ctx, "_lounge_response_sent", False):
            await ctx.send("Эта команда сейчас недоступна или у вас нет прав, сэр.")
    else:
        original = getattr(error, "original", error)
        log.error("Ошибка команды %s (%s)", ctx.message.id, type(original).__name__)
        await ctx.send(f"Не удалось выполнить команду, сэр. Код обращения {ctx.message.id}.")


@bot.event
async def on_application_command_error(interaction, error):
    if isinstance(error, nextcord.ApplicationCheckFailure):
        if not interaction.response.is_done():
            await interaction.response.send_message(
                "Эта команда сейчас недоступна или у вас нет прав, сэр.", ephemeral=True)
        return
    original = getattr(error, "original", error)
    log.error("Ошибка команды %s (%s)", interaction.id, type(original).__name__)
    send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
    await send(f"Не удалось выполнить команду, сэр. Код обращения {interaction.id}.", ephemeral=True)


@bot.event
async def on_ready():

    log.info(f"🎩 Lounge на месте. Вошёл как {bot.user}")
    log.info(f"   ID: {bot.user.id}")
    log.info(f"   Серверов: {len(bot.guilds)}")

    try:
        await initialize_bot()
        await recover()
        await on_resumed()
    except Exception:
        log.exception("❌ Инициализация не завершена; бот отключается во избежание частичной работы")
        await bot.close()
        return

    await bot.change_presence(
        activity=nextcord.Activity(
            type=nextcord.ActivityType.watching,
            name="Good Games Only 🎲"
        )
    )

@bot.event
async def on_thread_delete(thread):
    for name in ("Games", "Mafia", "DeckOfFates"):
        cog = bot.get_cog(name)
        if cog:
            await cog.on_guild_channel_delete(thread)


@bot.event
async def on_guild_join(guild: nextcord.Guild):
    """При добавлении на новый сервер — приветствие и логирование."""
    log.info("Добавлен на сервер %s", guild.id)

    target = guild.system_channel
    if target and target.permissions_for(guild.me).send_messages:
        embed = nextcord.Embed(
            title="🎩 Lounge прибыл",
            description=(
                "*Good Games Only.*\n\n"
                "Ваш вечерний распорядитель для настолок.\n"
                "Попробуйте `/lounge` — там всё."
            ),
            color=0xC5A028,
        )
        embed.set_footer(text=footer_text(guild.name))
        try:
            await target.send(embed=embed)
        except Exception as e:
            log.warning("Ошибка приветствия %s (%s)", guild.id, type(e).__name__)

@bot.slash_command(name="ping", description="Проверка связи с Lounge")
async def ping(interaction: Interaction):
    latency = round(bot.latency * 1000)
    await interaction.response.send_message(
        f"🎩 К вашим услугам, сэр. Пинг: `{latency}ms`"
    )
