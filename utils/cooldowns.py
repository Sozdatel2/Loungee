"""A shared per-user, per-command cooldown for slash and prefix invocations."""
import time
from collections import OrderedDict
import nextcord
from config import COMMAND_SECONDS
from utils.embeds import ORANGE, footer_text

class UserCooldown:
    def __init__(self, seconds=COMMAND_SECONDS, clock=time.monotonic):
        self.seconds = seconds
        self.clock = clock
        self.entries = OrderedDict()

    async def allow(self, interaction, name=None):
        now = self.clock()
        while self.entries and next(iter(self.entries.values()))[0] <= now:
            self.entries.popitem(last=False)

        name = name or interaction.application_command.name
        key = (interaction.user.id, name)
        previous = self.entries.get(key)

        if previous is None:
            self.entries[key] = (now + self.seconds, False)
            return True

        expires, notified = previous
        context = None if isinstance(interaction, nextcord.Interaction) else getattr(interaction, 'context', None)
        if context is not None:
            context._lounge_response_sent = True

        # Отправляем сообщение один раз за окно кулдауна
        if context is None or not notified:
            self.entries[key] = (expires, True)

            embed = nextcord.Embed(
                title="⏳ Не так быстро, сэр",
                description=f"Повторите эту команду через **{expires - now:.1f}** сек.",
                color=ORANGE
            )
            embed.set_footer(text=footer_text())
            await interaction.response.send_message(embed=embed, ephemeral=True)
        return False
