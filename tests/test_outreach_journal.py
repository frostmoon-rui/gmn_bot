import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from gmn_host_adapter import journal_outreach
from tool_recovery import DeliveryJournal


class OutreachJournalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'journal.db'
        self.db = Path(tmp.name) / 'state.db'
        self.connect = lambda: sqlite3.connect(self.db)
        self.target = SimpleNamespace(account=1, kind='group', target=2)
        db = self.connect()
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE social_pending_delivery(bot,kind,owner,token);
            CREATE TABLE social_outreach_v3(bot,kind,owner,sent);
            INSERT INTO social_pending_delivery VALUES(1,'group',2,'first');
        """)
        self.state = db

    async def run_once(self, sender):
        return await journal_outreach(DeliveryJournal(self.path), self.connect, self.target, sender)

    async def test_new_claim_and_changed_modality_after_crash_do_not_resend(self):
        voice = AsyncMock(return_value={'status': 'async', 'retcode': 1})
        self.assertEqual(await self.run_once(voice), {'status': 'async'})
        with self.state:
            self.state.execute("UPDATE social_pending_delivery SET token='second'")
        text = AsyncMock(return_value={'message_id': 9})
        self.assertEqual(await self.run_once(text), {'status': 'async'})
        text.assert_not_awaited()
        with self.state:
            self.state.execute("INSERT INTO social_outreach_v3 VALUES(1,'group',2,44)")
        self.assertEqual((await self.run_once(text))['message_id'], '9')
        self.assertEqual((await self.run_once(text))['message_id'], '9')
        text.assert_awaited_once()

    async def test_explicit_rejection_allows_text_but_empty_ack_does_not(self):
        sender = AsyncMock(side_effect=[{'status': 'failed'}, None])
        self.assertEqual(await self.run_once(sender), {'status': 'failed'})
        for _ in range(2):
            self.assertEqual(await self.run_once(sender), {'status': 'async'})
        self.assertEqual(sender.await_count, 2)

    async def test_revoked_claim_suppresses_send(self):
        with self.state:
            self.state.execute("DELETE FROM social_pending_delivery")
        sender = AsyncMock()
        self.assertTrue((await self.run_once(sender))['suppressed'])
        sender.assert_not_awaited()

    async def test_independent_journals_share_one_attempt(self):
        sender = AsyncMock(return_value={'message_id': 7})
        await asyncio.gather(*(self.run_once(sender) for _ in range(5)))
        sender.assert_awaited_once()
