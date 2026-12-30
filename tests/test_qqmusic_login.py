import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from music_capture import QQ_PLAYER_PAGE, _player_login_status, check_qqmusic_login
from open_music import MediaError, OpenMusic, Release


class QQMusicLoginProbeTests(unittest.TestCase):
    def setUp(self):
        try:
            from playwright.sync_api import TimeoutError as BrowserTimeout
        except ImportError:
            self.skipTest('The optional Playwright dependency is unavailable')
        self.browser_timeout = BrowserTimeout('simulated timeout')
        self.context, self.page = MagicMock(), MagicMock()
        self.page.url = QQ_PLAYER_PAGE
        self.page.goto.return_value.ok = True
        self.header = self.page.locator.return_value
        self.login = self.header.get_by_text.return_value.filter.return_value
        self.login.count.return_value = 1
        self.context.cookies.return_value = []

    def test_signed_in_when_player_shows_an_avatar(self):
        self.assertEqual(_player_login_status(self.page, self.context), 'signed_in')

    def test_signed_out_requires_a_visible_login_prompt_and_no_session_cookie(self):
        self.header.locator.return_value.first.wait_for.side_effect = self.browser_timeout
        self.assertEqual(_player_login_status(self.page, self.context), 'signed_out')
        self.context.cookies.return_value = [{'name': 'qqmusic_key', 'value': 'test-only'}]
        self.assertEqual(_player_login_status(self.page, self.context), 'unknown')

    def test_auth_request_timeout_does_not_look_like_logout(self):
        self.header.locator.return_value.first.wait_for.side_effect = self.browser_timeout

        def navigate(*args, **kwargs):
            handlers = dict(call.args for call in self.page.on.call_args_list)
            handlers['requestfailed'](SimpleNamespace(url='https://u.y.qq.com/test', failure='net::ERR_TIMED_OUT'))
            return self.page.goto.return_value

        self.page.goto.side_effect = navigate
        self.assertEqual(_player_login_status(self.page, self.context), 'unknown')

    def test_navigation_timeout_returns_unknown_and_closes_browser(self):
        self.page.goto.side_effect = self.browser_timeout
        self.context.pages = [self.page]
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory)
            (profile / 'Local State').touch()
            with patch('music_capture.qqmusic_profile', return_value=profile), \
                 patch('playwright.sync_api.sync_playwright') as browser:
                runtime = browser.return_value.__enter__.return_value
                runtime.chromium.launch_persistent_context.return_value = self.context
                self.assertEqual(check_qqmusic_login(), 'unknown')
        self.context.close.assert_called_once()


class QQMusicLoginNoticeTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_owner_is_notified_once_until_login_recovers(self):
        socket = SimpleNamespace(self_id=1, send=AsyncMock())
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / 'profile'
            with patch('open_music.qqmusic_profile', return_value=profile), \
                 patch('open_music.qqmusic_session_expiry', return_value=None), \
                 patch('open_music.check_qqmusic_login', side_effect=(
                     'signed_in', 'unknown', 'signed_out', 'signed_out', 'signed_in', 'signed_out')):
                worker = OpenMusic(None, None, None, qqmusic_browser=True, owner=4)
                await worker.check_browser_login(socket)
                await worker.check_browser_login(socket)
                socket.send.assert_not_awaited()
                await worker.check_browser_login(socket)
                # The persisted notice also survives a Bot restart.
                worker = OpenMusic(None, None, None, qqmusic_browser=True, owner=4)
                await worker.check_browser_login(socket)
                socket.send.assert_awaited_once()
                request = json.loads(socket.send.await_args.args[0])
                self.assertEqual(request['action'], 'send_private_msg')
                self.assertEqual(request['params']['user_id'], 4)
                self.assertNotIn('group_id', request['params'])
                await worker.check_browser_login(socket)
                await worker.check_browser_login(socket)
                self.assertEqual(socket.send.await_count, 2)

    async def test_failed_qq_download_runs_check_without_sending_login_text_to_group(self):
        tasks = []
        group_reply = AsyncMock()
        worker = OpenMusic(None, lambda job: tasks.append(asyncio.create_task(job)),
                           group_reply, qqmusic_browser=True, owner=4)
        song = Release('Title', 'Artist', '', 'https://i2.y.qq.com/a/song/Example')
        socket = SimpleNamespace(self_id=1, send=AsyncMock())
        with patch('open_music.prepare_qqmusic', side_effect=MediaError('download')), \
             patch('open_music.check_qqmusic_login', return_value='unknown') as probe:
            self.assertFalse(await worker._deliver(socket, 'group', 10, 5, None, None,
                                                   qqmusic=song, report_failure=False))
            await asyncio.gather(*tasks)
        probe.assert_called_once()
        group_reply.assert_not_awaited()
        socket.send.assert_not_awaited()

    async def test_expiry_warning_notifies_once_and_clears_after_relogin(self):
        import sqlite3
        import time as _time
        from datetime import datetime, timedelta, timezone
        from music_capture import qqmusic_session_expiry

        socket = SimpleNamespace(self_id=1, send=AsyncMock())
        epoch = datetime(1601, 1, 1, tzinfo=timezone.utc)
        def write_cookies(profile, exp_ts):
            db = profile / 'Default' / 'Network' / 'Cookies'
            db.parent.mkdir(parents=True, exist_ok=True)
            micros = int((datetime.fromtimestamp(exp_ts, tz=timezone.utc) - epoch).total_seconds() * 1_000_000)
            conn = sqlite3.connect(db)
            conn.execute('CREATE TABLE IF NOT EXISTS cookies (host_key TEXT, name TEXT, expires_utc INTEGER)')
            conn.execute('DELETE FROM cookies')
            conn.execute('INSERT INTO cookies VALUES (?, ?, ?)', ('.qq.com', 'qqmusic_key', micros))
            conn.commit()
            conn.close()

        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / 'profile'
            soon = _time.time() + 6 * 3600
            write_cookies(profile, soon)
            with patch('music_capture.qqmusic_profile', return_value=profile), \
                 patch('open_music.qqmusic_profile', return_value=profile):
                self.assertAlmostEqual(qqmusic_session_expiry(), soon, delta=2)
                worker = OpenMusic(None, None, None, qqmusic_browser=True, owner=4)
                await worker._check_expiry_warning(socket)
                await worker._check_expiry_warning(socket)
                socket.send.assert_awaited_once()
                write_cookies(profile, _time.time() + 48 * 3600)
                await worker._check_expiry_warning(socket)
                self.assertFalse((profile.parent / 'expiry-notified').exists())


class QQMusicLinuxCaptureHelpersTests(unittest.TestCase):
    def test_profile_and_executable_env_overrides(self):
        import os
        import music_capture as m

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profile = root / 'profile'
            cookies = profile / 'Default' / 'Network' / 'Cookies'
            cookies.parent.mkdir(parents=True, exist_ok=True)
            cookies.write_bytes(b'')
            shell_exe = root / 'chrome-headless-shell'
            shell_exe.write_bytes(b'')
            with patch.dict(os.environ, {
                'QQMUSIC_PROFILE_DIR': str(profile),
                'QQMUSIC_BROWSER_PATH': str(shell_exe),
            }, clear=False):
                self.assertEqual(m.qqmusic_profile(), profile)
                self.assertTrue(m.qqmusic_profile_ready())
                self.assertEqual(m.qqmusic_browser_executable(), shell_exe)
                self.assertTrue(m._is_headless_shell(shell_exe))
                opts = m._launch_kwargs(['--mute-audio'])
                self.assertEqual(opts['executable_path'], str(shell_exe))
                self.assertNotIn('channel', opts)

    def test_profile_ready_false_when_missing_state_and_cookies(self):
        import music_capture as m

        with tempfile.TemporaryDirectory() as directory:
            self.assertFalse(m.qqmusic_profile_ready(Path(directory)))

    def test_detect_direct_observes_jamendo_audio_and_ignores_non_audio(self):
        import music_capture as m

        source = 'https://www.jamendo.com/track/123456/demo-song'
        context = MagicMock()
        page = MagicMock()
        page.url = source
        context.new_page.return_value = page
        handlers = {}
        context.on.side_effect = lambda event, fn: handlers.__setitem__(event, fn)

        play = MagicMock()
        play.count.return_value = 1

        def click_play(**_kwargs):
            handlers['response'](SimpleNamespace(
                url='https://mp3d.jamendo.com/?trackid=123456&format=mp32',
                headers={'content-type': 'text/html; charset=utf-8'},
            ))
            handlers['response'](SimpleNamespace(
                url='https://mp3d.jamendo.com/?trackid=123456&format=mp32#audio',
                headers={'content-type': 'audio/mpeg'},
            ))

        play.first.click.side_effect = click_play
        page.locator.return_value = play

        result = m._detect_direct(context, source)
        self.assertEqual(result, ['https://mp3d.jamendo.com/?trackid=123456&format=mp32#audio'])
