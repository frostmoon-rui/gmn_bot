from io import BytesIO
from unittest import TestCase
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError, URLError
from urllib.request import Request

from dress_album import _github_json


@patch("dress_album.time.sleep")
class DressReadTests(TestCase):
    url = "https://example.invalid/user"

    def test_timeout_then_gateway_then_success(self, sleep):
        opener = Mock()
        opener.open.side_effect = [
            URLError(TimeoutError()), HTTPError(self.url, 503, "", {}, None),
            BytesIO(b'{"login":"tester"}'),
        ]
        self.assertEqual(_github_json(opener, Request(self.url)), {"login": "tester"})
        self.assertEqual(sleep.call_args_list, [call(1), call(2)])

    def test_bounded_network_failure(self, sleep):
        opener = Mock()
        opener.open.side_effect = ConnectionResetError()
        with self.assertRaises(ConnectionResetError):
            _github_json(opener, Request(self.url))
        self.assertEqual(opener.open.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_missing_and_unauthorized(self, sleep):
        opener = Mock()
        opener.open.side_effect = [HTTPError(self.url, n, "", {}, None) for n in (404, 401)]
        self.assertIsNone(_github_json(opener, Request(self.url), missing=True))
        with self.assertRaisesRegex(RuntimeError, "401"):
            _github_json(opener, Request(self.url))
        sleep.assert_not_called()

    def test_ambiguous_writes_are_never_replayed(self, sleep):
        for method in ("POST", "PUT"):
            for error in (URLError(TimeoutError()), HTTPError(self.url, 502, "", {}, None)):
                opener = Mock()
                opener.open.side_effect = error
                with self.assertRaises((URLError, RuntimeError)):
                    _github_json(opener, Request(self.url, b"{}", method=method))
                opener.open.assert_called_once()
        sleep.assert_not_called()
