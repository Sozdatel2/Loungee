import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
import nextcord
from nextcord.ext import commands

from lounge.app import Lounge, on_command_error
from lounge.discord.prefix import PrefixInteraction
from lounge.services.manager import game_manager


class PrefixTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = Lounge()
        self.bot._connection.user = SimpleNamespace(id=999)
        from lounge.discord.commands.general import Lobby
        from lounge.discord.commands.games import Games
        from lounge.discord.commands.mafia import Mafia
        from lounge.discord.commands.developer import Developer
        from lounge.discord.commands.casino import Casino
        from lounge.discord.commands.deck_of_fates import DeckOfFates
        for cog in (Lobby, Games, Mafia, Developer, Casino, DeckOfFates):
            self.bot.add_cog(cog(self.bot))
        self.author = SimpleNamespace(id=111111111111111111, bot=False,
                                      display_name='Tester', mention='<@111111111111111111>',
                                      send=AsyncMock(), display_avatar=SimpleNamespace(url='https://example.com/avatar.png'))
        self.other = Mock(spec=nextcord.Member)
        self.other.id = 222222222222222222
        self.other.bot = False
        self.other.mention = '<@222222222222222222>'
        self.guild = SimpleNamespace(id=1, name='Test Server',
                                     get_member=lambda uid: self.other if uid == self.other.id else self.author)
        self.channel = SimpleNamespace(id=2)

    async def asyncTearDown(self):
        for name in tuple(self.bot.cogs):
            self.bot.remove_cog(name)
        await self.bot.close()
        for game in game_manager.list_active():
            game_manager.remove(game.channel_id)

    async def context(self, text):
        message = SimpleNamespace(id=12345, content=text, author=self.author, channel=self.channel,
                                  guild=self.guild, _state=self.bot._connection, attachments=[], mentions=[self.other])
        ctx = await self.bot.get_context(message)
        ctx.send = AsyncMock(return_value=SimpleNamespace(id=10, delete=AsyncMock()))
        return ctx

    def assert_public_reply(self, ctx):
        ctx.send.assert_awaited_once()
        kwargs = ctx.send.await_args.kwargs
        self.assertEqual(kwargs["reference"].message_id, ctx.message.id)
        self.assertEqual(kwargs["reference"].channel_id, ctx.channel.id)
        self.assertFalse(kwargs["mention_author"])
        self.author.send.assert_not_awaited()

    async def test_daily_reply_payload_on_claim_and_repeat(self):
        self.guild.me = self.bot.user
        self.channel.permissions_for = lambda _: nextcord.Permissions(send_messages=True, read_message_history=True)
        for command, amount, expected in (("L.daily", 10, "10 фишек"), ("l.daily", 0, "уже забрали")):
            with self.subTest(command=command):
                self.bot.command_cooldown.entries.clear()
                ctx = await self.context(command)
                del ctx.send
                with (patch("lounge.storage.db.claim_daily", return_value=(amount, 1)) as claim,
                      patch.object(ctx._state.http, "send_message", new=AsyncMock()) as send,
                      patch.object(ctx._state, "create_message")):
                    await ctx.command.invoke(ctx)
                claim.assert_awaited_once_with(self.guild.id, self.author.id, self.author.display_name)
                send.assert_awaited_once()
                self.assertEqual(send.await_args.args[0], self.channel.id)
                self.assertIn(expected, send.await_args.args[1])
                payload = send.await_args.kwargs
                self.assertEqual(payload["message_reference"]["message_id"], ctx.message.id)
                self.assertFalse(payload["message_reference"]["fail_if_not_exists"])
                self.assertFalse(payload["allowed_mentions"]["replied_user"])
                self.author.send.assert_not_awaited()

    async def test_regular_feedback_replies_in_channel(self):
        self.bot.is_owner = AsyncMock(return_value=False)
        with patch("lounge.discord.commands.casino.settle", side_effect=ValueError("Недостаточно фишек.")):
            for text in ("L.support", "l.rules", "L.help unknown", "L.help developer",
                         "l.game-cancel", "L.transfer-host <@222222222222222222>", "L.slots 10"):
                with self.subTest(command=text):
                    self.bot.command_cooldown.entries.clear()
                    ctx = await self.context(text)
                    await ctx.command.invoke(ctx)
                    self.assert_public_reply(ctx)

    async def test_cooldown_and_errors_use_one_reply(self):
        ctx = await self.context("L.daily")
        with patch("lounge.storage.db.claim_daily", return_value=(10, 1)) as claim:
            await ctx.command.invoke(ctx)
            again = await self.context("l.daily")
            with self.assertRaises(commands.CheckFailure) as error:
                await again.command.invoke(again)
            await on_command_error(again, error.exception)
            claim.assert_awaited_once()
        self.assert_public_reply(again)
        self.assertIn("Не так быстро", again.send.await_args.kwargs["embed"].title)
        invalid = await self.context("L.game-start invalid")
        with self.assertRaises(commands.BadArgument) as error:
            await invalid.command.invoke(invalid)
        await on_command_error(invalid, error.exception)
        self.assert_public_reply(invalid)

    async def test_invite_reply_mentions_only_opponent(self):
        ctx = await self.context("L.deck-start <@222222222222222222>")
        await ctx.command.invoke(ctx)
        self.assert_public_reply(ctx)
        kwargs = ctx.send.await_args.kwargs
        self.assertEqual([u.id for u in kwargs["allowed_mentions"].users], [self.other.id])
        self.assertIn("view", kwargs)

    async def test_personal_information_has_no_public_reference(self):
        self.bot._connection._guilds = {1: self.guild}
        with patch("lounge.storage.db.history", return_value=[]):
            for text in ("L.transactions", "l.active"):
                with self.subTest(command=text):
                    self.author.send.reset_mock()
                    ctx = await self.context(text)
                    await ctx.command.invoke(ctx)
                    ctx.send.assert_not_awaited()
                    self.author.send.assert_awaited_once()
                    self.assertNotIn("reference", self.author.send.await_args.kwargs)

    async def test_private_defer_stays_private_when_followup_omits_flag(self):
        ctx = await self.context("L.transactions")
        interaction = PrefixInteraction(ctx)
        await interaction.response.defer(ephemeral=True)
        await interaction.followup.send("private")
        ctx.send.assert_not_awaited()
        self.author.send.assert_awaited_once()

    async def test_without_history_permission_answer_stays_in_channel(self):
        self.guild.me = self.bot.user
        self.channel.permissions_for = lambda _: nextcord.Permissions(send_messages=True)
        ctx = await self.context("L.support")
        await ctx.command.invoke(ctx)
        ctx.send.assert_awaited_once()
        self.assertNotIn("reference", ctx.send.await_args.kwargs)
        self.author.send.assert_not_awaited()

    async def test_registry_excludes_owner_slashes_and_removed_alias(self):
        slash = {c.name for c in self.bot.get_application_commands(rollout=True)}
        self.assertFalse({'servers', 'get-sid', 'get-inv', 'host-transfer'} & slash)
        self.assertIsNone(self.bot.get_command('host-transfer'))
        self.assertTrue(slash <= set(self.bot.all_commands))
        self.assertTrue({'servers', 'get-sid', 'get-inv'} <= set(self.bot.all_commands))

    async def test_upper_and_lower_prefix_help_work(self):
        for text in ('L.help', 'l.help'):
            self.bot.command_cooldown.entries.clear()
            ctx = await self.context(text)
            await ctx.command.invoke(ctx)
            embed = ctx.send.call_args.kwargs['embed']
            self.assert_public_reply(ctx)
            self.assertIn('Справочник', embed.title)
            self.assertTrue(any('/transfer-host' in field.value for field in embed.fields))
            self.assertLess(len(embed), 6000)

    async def test_optional_profile_argument_defaults_to_self(self):
        ctx = await self.context('L.profile')
        with patch('lounge.storage.db.profile', new=AsyncMock(return_value=None)) as lookup:
            await ctx.command.invoke(ctx)
        lookup.assert_awaited_once_with(1, self.author.id)
        self.assert_public_reply(ctx)
        self.assertIn('Tester', ctx.send.call_args.kwargs['embed'].title)

    async def test_member_conversion_and_transfer(self):
        lobby = game_manager.create('mafia_lite', 1, 2, self.author.id)
        lobby.players.append(self.other.id)
        ctx = await self.context('L.transfer-host <@222222222222222222>')
        await ctx.command.invoke(ctx)
        self.assertEqual(lobby.host_id, self.other.id)

    async def test_game_choice_validation(self):
        ctx = await self.context('L.game-start invalid')
        with self.assertRaises(commands.BadArgument):
            await ctx.command.invoke(ctx)
        self.assertFalse(game_manager.has_active(2))

    async def test_prefix_lobby_posts_buttons_and_records_response_id(self):
        ctx = await self.context('L.game-start mafia_lite')
        await ctx.command.invoke(ctx)
        lobby = game_manager.get(2)
        self.assert_public_reply(ctx)
        self.assertEqual(lobby.message_id, 10)
        self.assertIn('view', ctx.send.call_args.kwargs)

    async def test_native_owner_check_blocks_before_callback(self):
        self.bot.is_owner = AsyncMock(return_value=False)
        for text in ('L.servers', 'L.get-sid Test Server', 'L.get-inv 123'):
            ctx = await self.context(text)
            with self.assertRaises(commands.NotOwner):
                await ctx.command.invoke(ctx)
        self.author.send.assert_not_awaited()

    async def test_owner_multiword_lookup_and_private_response(self):
        self.bot.is_owner = AsyncMock(return_value=True)
        self.bot._connection._guilds = {1: self.guild}
        ctx = await self.context('L.get-sid Test Server')
        await ctx.command.invoke(ctx)
        self.assertIn('Test Server', self.author.send.call_args.kwargs['embed'].description)
        ctx.send.assert_not_awaited()

    async def test_closed_dms_never_publish_private_data(self):
        self.author.send.side_effect = nextcord.Forbidden(SimpleNamespace(status=403, reason='Forbidden'), 'test')
        ctx = await self.context('L.transactions')
        with patch('lounge.storage.db.history', return_value=[]):
            await ctx.command.invoke(ctx)
        self.assertEqual(ctx.send.await_args.kwargs['reference'].message_id, ctx.message.id)
        self.assertNotIn('embed', ctx.send.await_args.kwargs)
        self.assertNotIn('view', ctx.send.await_args.kwargs)
        self.assertNotIn('Мои операции', str(ctx.send.call_args))
        self.assertIn('ЛС', ctx.send.call_args.args[0])

    async def test_application_checks_also_apply_to_prefix(self):
        slash = next(c for c in self.bot.get_application_commands(rollout=True) if c.name == 'lounge')
        with patch.object(slash, 'checks', [lambda interaction: False]):
            ctx = await self.context('L.lounge')
            with self.assertRaises(commands.CheckFailure):
                await ctx.command.invoke(ctx)
        ctx.send.assert_not_awaited()

    async def test_new_slash_automatically_gets_prefix_variant(self):
        @self.bot.slash_command(name='future', description='future command')
        async def future(interaction, count: int):
            await interaction.response.send_message(str(count))
        self.bot.add_all_application_commands()
        ctx = await self.context('L.future 7')
        await ctx.command.invoke(ctx)
        self.assertEqual(ctx.send.call_args.args[0], '7')

    async def test_reload_removes_old_prefix_wrappers(self):
        from lounge.discord.commands.general import Lobby
        self.bot.remove_cog('Lobby')
        self.bot.add_cog(Lobby(self.bot))
        ctx = await self.context('L.help')
        await ctx.command.invoke(ctx)
        self.assertIn('Справочник', ctx.send.call_args.kwargs['embed'].title)

    async def test_prefix_is_blocked_until_initialization(self):
        import lounge.app as main
        self.bot.add_check(main.prefix_ready)
        ctx = await self.context('L.lounge')
        with patch.object(main, '_initialized', False):
            with self.assertRaises(commands.CheckFailure):
                await ctx.command.invoke(ctx)
        self.assert_public_reply(ctx)
        self.assertIn('готовится', ctx.send.call_args.args[0])

    async def test_new_command_permissions_cannot_be_bypassed_by_prefix(self):
        @self.bot.slash_command(name='restricted', description='restricted',
                               default_member_permissions=nextcord.Permissions(manage_guild=True))
        async def restricted(interaction):
            await interaction.response.send_message('secret')
        self.bot.add_all_application_commands()
        self.author.guild_permissions = nextcord.Permissions.none()
        ctx = await self.context('L.restricted')
        with self.assertRaises(commands.CheckFailure):
            await ctx.command.invoke(ctx)
        ctx.send.assert_not_awaited()
