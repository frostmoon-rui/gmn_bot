import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import open_music as music


class AuthorizedMusicTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.audio = self.root / 'demo.wav'
        self.audio.write_bytes(b'fixture')
        self.row = dict(title='Demo', creator='Artist', filename=self.audio.name, aliases=['A tune'])
        self.index = self.root / 'catalog.json'
        self.index.write_text(json.dumps([self.row]))

    def test_index_only_exact_unique_and_artist(self):
        with patch.dict(os.environ, AUTHORIZED_MUSIC_DIR=str(self.root)):
            tracks = music.load_local_catalog()
        self.assertEqual(len(tracks), 1)
        self.assertNotIn(str(self.root), repr(tracks))
        self.assertIs(music.configured_local_track(tracks, 'A tune - Artist'), tracks[0])
        for q in ('Demo - Other', 'Dem', 'Demo live'):
            self.assertIsNone(music.configured_local_track(tracks, q))
        self.assertIsNone(music.configured_local_track(tracks * 2, 'Demo'))
        self.index.unlink()
        self.assertEqual(music.load_local_catalog(self.root), [])

    def test_reject_invalid_catalog_and_size(self):
        for name in ['../demo.wav', 'a\\demo.wav', '/demo.wav', 'bad.txt', 'demo.wav:stream', 'a%2fwav']:
            self.index.write_text(json.dumps([self.row | dict(filename=name)]))
            self.assertEqual(music.load_local_catalog(self.root), [])
        self.index.write_text(json.dumps([self.row | dict(title='[CQ:at,qq=all]')]))
        self.assertEqual(music.load_local_catalog(self.root), [])
        self.index.write_text(json.dumps([self.row]))
        with patch.object(music, 'AUDIO_LIMIT', 2):
            self.assertEqual(music.load_local_catalog(self.root), [])

    def test_delivery_rechecks_permission_and_uses_private_copy(self):
        track, = music.load_local_catalog(self.root)
        with patch.object(music, 'normalize_audio', return_value=('mock', 70)) as normalize, \
                patch.object(music, '_encode_track', return_value=('mp3', [])) as encode:
            music.prepare_local(track, 'tool', self.root, directory=self.root)
            self.assertNotEqual(normalize.call_args.args[1], self.audio)
            self.assertTrue(encode.call_args.kwargs['voice_preview'])
            self.index.write_text('[]')
            with self.assertRaises(music.MediaError):
                music.prepare_local(track, 'tool', self.root, directory=self.root)
            normalize.assert_called_once()

    def test_symlink_and_hardlink_rejected(self):
        link = self.root / 'link.wav'
        os.link(self.audio, link)
        self.assertFalse(music.load_local_catalog(self.root))
        link.unlink()
        self.audio.rename(link)
        try:
            self.audio.symlink_to(link)
        except OSError:
            self.skipTest('Symlink privileges unavailable')
        self.assertFalse(music.load_local_catalog(self.root))
        self.audio.unlink()
        link.rename(self.audio)
        self.index.rename(link)
        self.index.symlink_to(link)
        self.assertFalse(music.load_local_catalog(self.root))

    async def test_local_hit_precedes_provider(self):
        bot = music.OpenMusic(sys.executable, None, None, local_music_dir=self.root)
        bot._deliver = AsyncMock(return_value=True)
        await bot._search('key', None, 'private', None, 1, 'Demo')
        bot._deliver.assert_awaited_once()
        self.assertIsInstance(bot.results['key'][1][0][0], music.LocalTrack)
