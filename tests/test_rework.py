import asyncio
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import nextcord

from lounge import app
from lounge.discord.commands.deck_of_fates import DeckOfFates
from lounge.discord.commands.games import Games, LobbyView
from lounge.discord.commands.general import Lobby
from lounge.discord.commands.mafia import Mafia
from lounge.discord.views import Tables
from lounge.games.cards import CARDS
from lounge.games.deck import Board, Duel
from lounge.games.mafia import MafiaRules, ABSTAIN
from lounge.services.manager import game_manager
from lounge.services.sessions import GameClock
from test_deck_of_fates import request
from test_mafia import game, interaction


class RuleTests(unittest.TestCase):
    def test_role_limits_and_allies(self):
        for size in range(4, 16):
            players = list(range(1, size+1))
            table = MafiaRules("lite" if size <= 6 else "full", players)
            table.assign_roles(players)
            count = 1 if size <= 7 else 2 if size <= 9 else 3
            self.assertEqual(len(table.mafia_ids()), count)
            self.assertEqual(table.expected_night_actions(), count + 2 * (size >= 7))
            self.assertFalse(set(table.mafia_ids()).intersection(table.action_targets("kill", 1)))

    def test_tie_is_independent_of_order(self):
        for first, second in ((5, 6), (6, 5)):
            g = game()
            self.assertFalse(g.register_action("kill", 1, 2))
            self.assertTrue(g.register_action("kill", 1, first))
            self.assertTrue(g.register_action("kill", 2, second))
            self.assertIsNone(g.decide_night().victim)
            self.assertFalse(g.dead)

    def test_abstention_resets_inactivity(self):
        g = game()
        g.phase = "vote"
        self.assertEqual(g.decide_vote().empty_rounds, 1)
        g.reset_round()
        self.assertTrue(g.register_vote(3, ABSTAIN, g.day))
        self.assertEqual(g.decide_vote().empty_rounds, 0)
        self.assertFalse(g.register_vote(3, 5, g.day))

    def test_scores_preview_hand_and_misses(self):
        cards = tuple(next(c for c in CARDS if c.power == n) for n in (5, 7, 8))
        for row, expected in (("past", 8), ("present", 20), ("future", 6)):
            self.assertEqual(Board(**{row: cards}).score, expected)
        duel = Duel.deal(11, 12, CARDS)
        self.assertEqual(len(set(duel.hands[0] + duel.hands[1])), 10)
        self.assertEqual(duel.preview(11, CARDS[0].id), dict.fromkeys(("past","present","future"), 3))
        with self.assertRaises(ValueError):
            duel.hand(12)
        duel = duel.timeout().timeout().play(11, CARDS[0].id, "past")
        self.assertEqual(duel.misses, (0, 1))
        self.assertEqual(duel.timeout().outcome.winner, 11)


class InteractionTests(unittest.IsolatedAsyncioTestCase):
    def tearDown(self):
        for table in game_manager.list_active():
            game_manager.remove(table.channel_id)

    async def test_list_rechecks_access_and_owner(self):
        member = NS(id=5)
        allowed = set(range(11))
        guild = NS(id=1, name="club", get_member=lambda uid: member)
        def lookup(cid):
            if cid == 11:
                return None
            if cid == 12:
                private = Mock(spec=nextcord.Thread, guild=guild)
                private.is_private.return_value = True
                return private
            return NS(guild=guild, permissions_for=lambda user: NS(view_channel=cid in allowed))
        guild.get_channel_or_thread = lookup
        bot = NS(get_guild=lambda gid: guild, get_cog=lambda name: None)
        for cid in range(55):
            game_manager.create("custom", 1, cid, 1)
        game_manager.create("custom", 2, 60, 5)
        view = Tables(member.id, guild, bot)
        embed = await view.render()
        self.assertIn("(11)", embed.title)
        self.assertEqual(embed.description.count("<#"), 8)
        self.assertFalse(await view.interaction_check(interaction(8)))
        allowed.clear()
        view.page = 1
        self.assertNotIn("<#", (await view.render()).description)
        self.assertEqual(view.page, 0)

    async def test_active_blocks_dm(self):
        i = request(1, guild=None)
        with patch.object(game_manager, "list_active") as lookup:
            await Lobby.active.callback(Lobby(None), i)
        lookup.assert_not_called()
        self.assertFalse(i.response.send_message.call_args.kwargs.get("ephemeral", False))

    async def test_revoke_admin_after_prompt(self):
        cog = DeckOfFates(None)
        self.addCleanup(cog.cog_unload)
        await cog.invite(request(2), 3)
        i = request(1, admin=True)
        await cog.deck_reset.callback(cog, i)
        view = i.response.send_message.call_args.kwargs["view"]
        await view.confirm.callback(request(1, admin=False))
        self.assertIn((1, 2), cog.games)

    async def test_reset_snapshot_excludes_new_tables(self):
        cog = DeckOfFates(None)
        self.addCleanup(cog.cog_unload)
        await cog.invite(request(2), 3)
        i = request(1, admin=True)
        await cog.deck_reset.callback(cog, i)
        view = i.response.send_message.call_args.kwargs["view"]
        await cog.invite(request(4), 5)
        await view.confirm.callback(i)
        self.assertEqual(list(cog.games), [(1, 4)])

    async def test_network_failure_does_not_confirm_play(self):
        cog = DeckOfFates(None)
        await cog.invite(request(1), 2)
        table = cog.games[1, 1]
        await cog.action(table.view, request(2), "accept")
        table.message.edit.side_effect = [TimeoutError(), None]
        i = request(1)
        await cog.action(table.view, i, "play", table.state.hand(1)[0].id, "past")
        self.assertNotIn("Карта разыграна", str(i.edit_original_message.call_args))
        self.assertFalse(cog.games)
        self.assertFalse(cog.messages)
        await cog.expire(table, table.version)
        self.assertEqual(table.message.edit.await_count, 3)

    async def test_expired_lobby_and_view_cleanup(self):
        table = game_manager.create("custom", 1, 2, 1)
        view = LobbyView(2, 1)
        table.expires_at = time.time() - 0.1
        i = interaction(5, table.game_id)
        await view.join.callback(i)
        self.assertEqual(table.players, [1])
        self.assertNotIn(view.start, view.children)
        table.message_id = 3
        await Games.on_raw_bulk_message_delete(NS(bot=None), NS(channel_id=2, message_ids={3, 5}))
        self.assertTrue(view.is_finished())
        self.assertFalse(game_manager.has_active(2))

    async def test_last_lobby_seat(self):
        table = game_manager.create("mafia_lite", 1, 2, 1)
        table.players.extend([2, 3, 4, 5])
        view = LobbyView(2, 1)
        async def join(uid):
            i = interaction(uid, table.game_id)
            i.response.defer = AsyncMock()
            i.followup = AsyncMock()
            await view.join.callback(i)
        await asyncio.gather(join(6), join(7))
        self.assertEqual(len(set(table.players)), 6)

    async def test_member_exit_and_empty_rounds(self):
        cog = Mafia(None)
        g = game()
        cog.games[2] = g
        g.channel = NS(guild=NS(name="club"), send=AsyncMock())
        g.kill(1, "test")
        await cog.on_member_remove(NS(id=1, guild=NS(id=1)))
        self.assertEqual(g.host_id, 2)
        await cog.on_member_remove(NS(id=2, guild=NS(id=1)))
        self.assertFalse(cog.games)
        g = game()
        g.phase = "vote"
        g.empty_rounds = 1
        g.channel = NS(guild=NS(name="club"), send=AsyncMock())
        cog.games[2] = g
        await cog.resolve_vote(g)
        self.assertFalse(cog.games)
        self.assertEqual(g.phase, "cancelled")

    async def test_clock_suspends_and_long_disconnect_cancels(self):
        clock = GameClock()
        with patch("lounge.services.sessions.time.monotonic", return_value=100) as now:
            clock.pause()
            now.return_value = 120
            self.assertEqual(clock.now(), 100)
            clock.resume()
            self.assertEqual(clock.now(), 100)
        cog = DeckOfFates(None)
        await cog.invite(request(1), 2)
        await cog.resume_games(20)
        self.assertTrue(cog.games)
        await cog.resume_games(70)
        self.assertFalse(cog.games)

    async def test_real_extension_registry_and_sync(self):
        bot = app.Lounge()
        self.addAsyncCleanup(bot.close)
        bot.sync_application_commands = AsyncMock()
        with (patch.object(app, "bot", bot), patch.object(app, "init_db", new=AsyncMock()),
              patch.object(app, "_initialized", False), patch.object(app, "_prepared", False),
              patch.object(app, "_initialization_lock", asyncio.Lock())):
            with self.assertRaises(RuntimeError):
                await app.initialize_bot()
            bot.sync_application_commands.assert_not_awaited()
            bot.slash_command(name="ping", description="ping")(app.ping.callback)
            await app.initialize_bot()
            await app.initialize_bot(reconnect=True)
            self.assertEqual(set(bot.all_commands), app.EXPECTED | {"health","stats","sessions","servers","get-sid","get-inv"})
            self.assertEqual(bot.sync_application_commands.await_count, 2)
            bot.sync_application_commands.assert_called_with(delete_unknown=False)
            app.init_db.assert_awaited_once()

    async def test_thousand_lobby_views_stop(self):
        for index in range(1000):
            if index % 100 == 0:
                await asyncio.sleep(0)
            table = game_manager.create("custom", 1, 2, 1)
            view = LobbyView(2, 1)
            self.assertEqual(view.cancel.custom_id, f"lobby:{table.game_id}:cancel")
            table.message_id = index
            payload = NS(channel_id=2, message_ids={index}, message_id=index)
            if index % 2:
                await Games.on_raw_bulk_message_delete(NS(bot=None), payload)
            else:
                await Games.on_raw_message_delete(NS(bot=None), payload)
            self.assertTrue(view.is_finished())
        self.assertFalse(game_manager.list_active())

    async def test_entrance_menu_becomes_public_rules(self):
        lobby = Lobby(None)
        i = request(1)
        i.guild = NS(id=1, name="club")
        await Lobby.lounge.callback(lobby, i)
        entrance = i.response.send_message.call_args.kwargs["view"]
        await entrance.rules.callback(i)
        self.assertFalse(i.response.send_message.call_args.kwargs.get("ephemeral", False))
        menu = i.response.send_message.call_args.kwargs["view"].children[0]
        i.data = {"values": ["full"]}
        await menu.callback(i)
        args = i.response.edit_message.call_args.kwargs
        self.assertIsNone(args["view"])
        self.assertIn("Full", args["embed"].title)
        self.assertNotIn("file", args)
