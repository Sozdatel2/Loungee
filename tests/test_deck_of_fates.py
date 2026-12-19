import asyncio
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from lounge.discord.commands.deck_of_fates import DeckOfFates, Rematch


def request(uid, guild=1, admin=False):
    return NS(user=NS(id=uid, guild_permissions=NS(administrator=admin)), guild_id=guild, channel_id=2,
              response=AsyncMock(), followup=AsyncMock(), edit_original_message=AsyncMock(),
              original_message=AsyncMock(return_value=NS(id=55, edit=AsyncMock())))


class DeckTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.cog = DeckOfFates(None)
        self.addCleanup(self.cog.cog_unload)
        await self.cog.invite(request(1), 2)
        self.game = self.cog.games[1, 1]

    async def accept(self):
        await self.cog.action(self.game.view, request(2), "accept")
        self.assertIs(self.cog.games[1, 2], self.game)

    async def test_invite_expires(self):
        await self.cog.action(self.game.view, request(3), "accept")
        self.assertTrue(self.game.pending)
        await self.cog.expire(self.game, 0)
        self.assertFalse(self.cog.games)

    async def test_simultaneous_invites(self):
        await self.cog.invite(request(3), 2)
        other = self.cog.games[1, 3]
        await asyncio.gather(self.accept(), self.cog.action(other.view, request(2), "accept"))
        self.assertFalse(self.cog.live(other))

    async def test_timeout_and_stale_timer(self):
        await self.accept()
        await self.cog.expire(self.game, 0)
        self.assertEqual(self.game.turn, 1)
        for version in (1, 2, 3):
            await self.cog.expire(self.game, version)
        self.assertFalse(self.cog.games)

    async def test_full_duel_and_rematch(self):
        await self.accept()
        game = self.game
        old = game.view
        for n in range(10):
            uid = game.turn
            card = game.state.hand(uid)[0].id
            if n == 2:
                await self.cog.action(old, request(uid), "play", card, "past")
                self.assertEqual(len(game.state.hand(uid)), 4)
            await self.cog.action(game.view, request(uid), "play", card, "present")
        self.assertFalse(self.cog.games)
        view = game.message.edit.call_args.kwargs["view"]
        self.assertIsInstance(view, Rematch)
        await view.children[0].callback(request(2))
        self.assertTrue(self.cog.games[1, 2].pending)

    async def test_deleted_message(self):
        await self.accept()
        await self.cog.on_raw_message_delete(NS(message_id=55))
        self.assertFalse(self.cog.games)

    async def test_buttons_select_card_and_resign(self):
        await self.game.view.children[0].callback(request(2))
        i = request(1)
        await self.game.view.children[0].callback(i)
        hand = i.response.send_message.call_args.kwargs["view"]
        i.data = {"values": [self.game.state.hand(1)[0].id]}
        await hand.children[0].callback(i)
        rows = i.response.edit_message.call_args.kwargs["view"]
        i.data = {"values": ["future"]}
        await rows.children[0].callback(i)
        self.assertEqual(len(self.game.state.boards[0].future), 1)
        i = request(2)
        await self.game.view.children[1].callback(i)
        self.assertTrue(self.cog.games)
        await i.response.send_message.call_args.kwargs["view"].children[0].callback(i)
        self.assertFalse(self.cog.games)

    async def test_declined_invitation_releases_sender(self):
        await self.game.view.children[1].callback(request(2))
        self.assertFalse(self.cog.games)
