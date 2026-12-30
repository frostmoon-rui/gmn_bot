import unittest
from unittest.mock import AsyncMock
from answer_quality import conversational, checked_search


def page(host):
    return {"url": "https://" + host + "/news", "text": "Published notice"}


class AnswerQualityTests(unittest.IsolatedAsyncioTestCase):
    def test_chat_only(self):
        self.assertEqual(conversational("Great question! Try again. Hope this helps!", "What now?"), "Try again.")
        for line in ("Of course not.", "Certainly!", "Great question! https://example.org"):
            self.assertEqual(conversational(line, "hello"), line)
        self.assertEqual(conversational("Certainly! Hello", "translate"), "Certainly! Hello")

    async def test_recover_without_forwarding_chat(self):
        search = AsyncMock(side_effect=[TimeoutError(), {"pages": [page("example.gov")]}])
        result = await checked_search(search, "opening times", "latest", "", "personal note")
        self.assertNotIn("personal note", str(search.await_args))
        self.assertFalse(result["weak_evidence"])
        self.assertEqual(len(result["pages"]), 1)

    async def test_two_mirrors_are_not_corroboration(self):
        search = AsyncMock(side_effect=[{"pages": [page("news.example.com")]},
                                        {"pages": [page("press.example.com")]}])
        self.assertTrue((await checked_search(search, "latest timetable", "web", ""))["weak_evidence"])
        self.assertEqual(search.await_count, 2)

    async def test_challenge_stops_retry(self):
        search = AsyncMock(return_value={"pages": [], "search_diagnostics":[{"state":"verification-required"}]})
        await checked_search(search, "test", "latest", "")
        search.assert_awaited_once()

    async def test_background_is_not_live_evidence(self):
        search = AsyncMock(side_effect=[{"pages": [page("en.wikipedia.org")]},
                                        {"pages": [page("www.example.com")]}])
        result = await checked_search(search, "news", "web", "", "latest update")
        self.assertTrue(result["weak_evidence"])
