import base64

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from album_backup import album_folder, backup, daily_album_backup, short_hash
from dress_album import inspect_input_risks, photo_pr_body, prepare_photo, submit_album, verify_clean_jpeg
from io import BytesIO
from PIL import Image


class AlbumBackupTests(unittest.IsolatedAsyncioTestCase):
    async def test_deduplication_stays_within_each_album_after_rename(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            old = album_folder(root, 'Old title', 'album-a')
            original = old / (short_hash('original') + '.jpg')
            original.write_bytes(b'fixture photo')
            second_album = album_folder(root, 'Second', 'album-b')
            (root / 'duplicate-references.json').write_text(json.dumps({
                (second_album.relative_to(root) / short_hash('copy')).as_posix():
                    original.relative_to(root).as_posix(),
            }), encoding='utf-8')
            ws = SimpleNamespace(closed=False)
            variant = {'spec': 6, 'url': {'url': 'https://fixture.photo.store.qq.com/p/0'}}
            def item(key):
                return {'image': {'lloc': key, 'photo_url': [variant]}}
            responses = [
                {'album_list': [{'album_id': 'album-a', 'name': 'New title'}],
                 'has_more': True, 'attach_info': 'second'},
                {'media_list': [item('original'), item('same-album-copy')]},
                {'album_list': [{'album_id': 'album-b', 'name': 'Second'}]},
                {'media_list': [item('copy')]},
            ]
            ws.send = AsyncMock(side_effect=responses * 2)
            with patch('album_backup.fetch_photo', return_value=(b'fixture photo', '.jpg')) as fetch:
                first = await backup(ws, '123', root)
                second = await backup(ws, '123', root)
            self.assertEqual(first['existing'], 1)
            self.assertEqual(first['duplicates'], 1)
            self.assertEqual(second['duplicates'], 1)
            self.assertEqual(first['saved'], 1)
            self.assertEqual(second['saved'], 0)
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(set(root.glob('*/*.jpg')),
                             {original, second_album / (short_hash('copy') + '.jpg')})
            self.assertEqual(json.loads(ws.send.await_args_list[2].args[0])['params']['attach_info'], 'second')


    async def test_dress_runs_after_interrupted_backup(self):
        with TemporaryDirectory() as temp:
            ws = SimpleNamespace(closed=False)
            with (patch('album_backup.backup', side_effect=ValueError),
                  patch('dress_album.submit_album', return_value='an album submission is awaiting review') as upload,
                  patch('album_backup.asyncio.sleep', side_effect=InterruptedError)):
                with self.assertRaises(InterruptedError):
                    await daily_album_backup(lambda: ws, '123', temp, 'selected', 'owner',
                                             originals_album_tag='selected')
            root = Path(temp) / '123'
            self.assertEqual(json.loads((root / 'daily-backup.json').read_text())['status'], 'interrupted')
            self.assertEqual(json.loads((root / 'daily-dress-upload.json').read_text())['status'], 'finished')
            upload.assert_called_once_with(root.resolve(), 'selected', 'owner', originals_album_tag='selected')

class DressTemplateTests(unittest.TestCase):
    def test_unconfirmed_album_cannot_start_an_upload(self):
        with patch("dress_album.github_token") as token:
            with self.assertRaisesRegex(RuntimeError, "originality confirmation"):
                submit_album(Path("."), "a" * 16, "owner", originals_album_tag="b" * 16)
        token.assert_not_called()

    def test_fills_approved_template_and_rejects_unknown_checks(self):
        template = (
            "<!-- pr-type: images -->\n"
            "### Checklist\n"
            "- [ ] Size / Images are under 1 MiB\n"
            "- [ ] Metadata/ High-sensitivity EXIF removed\n"
            "- [ ] Path / Folder under matching A-Z\n"
            "- [ ] Ownership / Images are original and not stolen from others\n"
        )
        def api(path):
            self.assertEqual(path, "/repos/Cute-Dress/Dress/contents/.github/PULL_REQUEST_TEMPLATE/images.md?ref=main")
            return {"type": "file", "encoding": "base64", "content": base64.b64encode(template.encode())}

        body = photo_pr_body(api, "/repos/Cute-Dress/Dress", "main")
        self.assertEqual(body.count("- [x]"), 4)
        self.assertIn("- [x] Ownership", body)
        self.assertTrue(body.startswith("<!-- pr-type: images -->"))
        template += "  * [ ] Extra upstream instruction\n"
        with self.assertRaisesRegex(RuntimeError, "unverified item"):
            photo_pr_body(api, "/repos/Cute-Dress/Dress", "main")

    def test_verify_clean_jpeg_and_input_risk_stripping(self):
        with TemporaryDirectory() as temp:
            buf = BytesIO()
            Image.new("RGB", (64, 64), (120, 140, 160)).save(buf, "JPEG", quality=88, optimize=True)
            base_jpeg = buf.getvalue()
            verify_clean_jpeg(base_jpeg)

            def seg(marker, payload):
                return bytes([0xFF, marker]) + (len(payload) + 2).to_bytes(2, "big") + payload

            dirty = (
                base_jpeg[:2]
                + seg(0xE1, b"Exif\x00\x00dummy")
                + seg(0xE2, b"MPF\x00dummy")
                + seg(0xE5, b"CLOUD_WATER\x00PK\x03\x04dummy")
                + seg(0xFE, b"comment")
                + base_jpeg[2:]
                + b"\x00\x00\x00\x18ftypmp42"
            )
            self.assertEqual(
                set(inspect_input_risks(dirty)),
                {"APP1:Exif", "APP2:MPF", "APP5", "COM", "trailing-data"},
            )
            with self.assertRaises(ValueError):
                verify_clean_jpeg(dirty)
            with self.assertRaises(ValueError):
                verify_clean_jpeg(base_jpeg + b"\x00")
            with self.assertRaises(ValueError):
                verify_clean_jpeg(base_jpeg[:2] + seg(0xFE, b"x") + base_jpeg[2:])

            dirty_path = Path(temp) / ("0" * 16 + ".jpg")
            dirty_path.write_bytes(dirty)
            cleaned = prepare_photo(dirty_path)
            verify_clean_jpeg(cleaned)
            self.assertEqual(inspect_input_risks(cleaned), [])

    def test_submit_album_anonymizes_pr_title(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            tag = "a" * 16
            album = root / f"PrivateAlbumName--{tag}"
            album.mkdir()
            photo_path = album / ("1" * 16 + ".jpg")
            Image.new("RGB", (32, 32), (10, 20, 30)).save(photo_path, "JPEG")
            calls = []

            def fake_api(path, payload=None, method=None, missing=False):
                calls.append((path, payload, method))
                if path == "/user":
                    return {"login": "tester"}
                if path == "/repos/tester/Dress":
                    return {"parent": {"full_name": "Cute-Dress/Dress"}}
                if path == "/repos/Cute-Dress/Dress":
                    return {"default_branch": "main"}
                if path.startswith("/repos/Cute-Dress/Dress/contents/T/tester?"):
                    return None
                if path.startswith("/repos/Cute-Dress/Dress/pulls?state=open"):
                    return []
                if path.startswith("/repos/Cute-Dress/Dress/pulls?state=all"):
                    return []
                if path.startswith("/repos/Cute-Dress/Dress/contents/.github/PULL_REQUEST_TEMPLATE/images.md"):
                    tpl = (
                        "<!-- pr-type: images -->\n"
                        "- [ ] Size / Images are under 1 MiB\n"
                        "- [ ] Metadata/ High-sensitivity EXIF removed\n"
                        "- [ ] Path / Folder under matching A-Z\n"
                        "- [ ] Ownership / Images are original and not stolen from others\n"
                    )
                    return {"type": "file", "encoding": "base64", "content": base64.b64encode(tpl.encode()).decode()}
                if path == "/repos/tester/Dress/git/ref/heads/gmn-album-dress-" + path.split("-")[-1]:
                    return None
                if "/git/ref/heads/" in path:
                    return None if path.startswith("/repos/tester/Dress/") else {"object": {"sha": "abc"}}
                if path == "/repos/tester/Dress/git/refs":
                    return {}
                if path.startswith("/repos/tester/Dress/contents/T/tester/"):
                    return None if method is None else {}
                if "/compare/" in path:
                    return {"files": [{"filename": p} for p, _, m in calls if m == "PUT" for p in [p.split("/contents/")[1]]]}
                if path == "/repos/Cute-Dress/Dress/pulls" and payload is not None:
                    return {"number": 999}
                raise AssertionError(f"Unexpected api call: {path} {method}")

            import dress_album
            from unittest.mock import MagicMock
            def make_opener(*args, **kwargs):
                op = MagicMock()
                def fake_open(req, timeout=20):
                    url = req.full_url.removeprefix("https://api.github.com")
                    payload = json.loads(req.data.decode()) if req.data else None
                    res = fake_api(url, payload, req.get_method())
                    if res is None:
                        from urllib.error import HTTPError
                        raise HTTPError(req.full_url, 404, "Not Found", {}, BytesIO())
                    resp = MagicMock()
                    resp.__enter__.return_value = BytesIO(json.dumps(res).encode())
                    return resp
                op.open.side_effect = fake_open
                return op

            with patch.object(dress_album, "github_token", return_value="tok"), \
                 patch.object(dress_album, "build_opener", side_effect=make_opener):
                result = submit_album(root, tag, "tester", originals_album_tag=tag)
            self.assertEqual(result, "submitted 1 photos in PR #999")
            pr_call = [payload for path, payload, method in calls if path == "/repos/Cute-Dress/Dress/pulls" and payload]
            self.assertEqual(len(pr_call), 1)
            self.assertEqual(pr_call[0]["title"], "Add new outfit photo")
            self.assertNotIn("PrivateAlbumName", pr_call[0]["title"])
