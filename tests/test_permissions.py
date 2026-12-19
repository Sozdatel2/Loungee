import unittest
from lounge.discord.commands.deck_of_fates import DeckOfFates
from test_deck_of_fates import request


class Permissions(unittest.IsolatedAsyncioTestCase):
    async def test_admin_only_and_local_reset(self):
        cog = DeckOfFates(None)
        self.addCleanup(cog.cog_unload)
        for guild in (1, 2):
            await cog.invite(request(1, guild), 2)
        reset = cog.deck_reset
        self.assertEqual(reset.get_default_member_permissions_value(), 8)
        await reset.callback(cog, request(1))
        self.assertEqual(len(cog.games), 2)
        i = request(1, admin=True)
        await reset.callback(cog, i)
        self.assertEqual(len(cog.games), 2)
        await i.response.send_message.call_args.kwargs["view"].children[0].callback(i)
        self.assertEqual(list(cog.games), [(2, 1)])
