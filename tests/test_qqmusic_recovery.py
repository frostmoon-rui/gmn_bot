import unittest
from unittest.mock import MagicMock, patch

import music_capture as m


class LoginRecovery(unittest.TestCase):
    def setUp(self):
        self.page = MagicMock(url=m.QQ_PLAYER_PAGE)
        self.frame = MagicMock(url='https://graph.qq.com/oauth')
        self.page.frames = [self.frame]
        self.tile = self.frame.locator.return_value
        self.tile.count.return_value = 1
        self.ctx = MagicMock()
        self.status = patch.object(m, '_player_login_status').start()
        self.addCleanup(patch.stopall)

    def test_expired_rechecks_after_matching_tile(self):
        self.status.side_effect = ['signed_out', 'signed_in']
        self.assertEqual(m._recover_login(self.page, self.ctx, 12345), 'signed_in')
        self.assertIn('uin="12345"', self.frame.locator.call_args.args[0])
        self.tile.click.assert_called_once()

    def test_no_wrong_account_or_untrusted_frame(self):
        self.assertFalse(m._quick_login(self.page, None))
        self.tile.count.return_value = 2
        self.assertFalse(m._quick_login(self.page, 12345))
        self.tile.count.return_value = 1
        self.frame.url = 'https://graph.qq.com.example.org/'
        self.assertFalse(m._quick_login(self.page, 12345))
        self.tile.click.assert_not_called()

    def test_unknown_and_fresh_skip(self):
        self.status.side_effect = ['unknown', 'signed_in']
        self.ctx.cookies.return_value = [{'name':'qm_keyst','expires':m.time.time()+90000}]
        for status in ('unknown', 'signed_in'):
            self.assertEqual(m._recover_login(self.page, self.ctx, 12345), status)
        self.page.goto.assert_not_called()
        self.tile.click.assert_not_called()

    def test_near_expiry_recheck(self):
        self.status.return_value = 'signed_in'
        self.ctx.cookies.side_effect = [[{'name':'qm_keyst','expires':m.time.time()+v}] for v in (60,90000)]
        self.assertEqual(m._recover_login(self.page, self.ctx, 12345), 'signed_in')
        self.page.goto.assert_called_once()
        self.assertEqual(self.status.call_count, 2)
        self.ctx.add_cookies.assert_not_called()
