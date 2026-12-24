from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock
from vision_answer import social_image_prompt, social_image_reply


class PictureConversation(IsolatedAsyncioTestCase):
    def prompt(self, **changes):
        args = dict(addressed=True, attached=True, quoted=False, caption='', explicit=False, language='en')
        return social_image_prompt(**(args | changes))

    def test_scope(self):
        self.assertFalse(self.prompt(addressed=False))
        self.assertFalse(self.prompt(explicit=True))
        self.assertFalse(self.prompt(attached=False))
        self.assertTrue(self.prompt(attached=False, quoted=True))
        self.assertFalse(self.prompt(attached=False, quoted=True, caption='different topic'))
        self.assertIn('how about this?', self.prompt(caption='how about this?'))

    async def test_private_sticker_uses_image_and_scoped_cache(self):
        provider = AsyncMock(return_value='[CQ:at,qq=all] Hug!')
        pics = [(b'sticker', 'image/jpeg')]
        for user in [1, 1, 2]:
            result = await social_image_reply(provider, pics, self.prompt(), ('private', user))
            self.assertNotIn('[CQ:', result)
        self.assertEqual(provider.await_count, 2)
        provider.assert_awaited_with(b'sticker', 'image/jpeg', question=self.prompt())

    async def test_no_invented_reaction_on_failure(self):
        provider = AsyncMock(side_effect=TimeoutError)
        self.assertEqual(await social_image_reply(provider, [(b'other','image/png')], self.prompt(), (3,)), '')
