"""Offline, seeded scheduling and SQLite contention checks."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from contextvars import ContextVar
import gc
import math
from pathlib import Path
import random
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch
import warnings

from gemini_route import GeminiRoute, HELIUM, HYDROGEN, mimo_deadline, passive_turn
from job_progress import finish_progress, with_progress
import paid_gemini as ledger


class ServerDisconnectedError(ConnectionError):
    pass


def transient(code):
    error = RuntimeError()
    error.code = code
    return error


def client(call):
    return NS(aio=NS(models=NS(generate_content=call)))


@contextmanager
def monitor():
    loop = asyncio.get_running_loop()
    old = loop.get_exception_handler()
    events = []
    loop.set_exception_handler(lambda _, ctx: events.append(ctx.get("message")))
    try:
        with warnings.catch_warnings(record=True) as seen:
            warnings.simplefilter("always")
            yield
            gc.collect()
            assert not events, events
            assert not [w for w in seen if issubclass(w.category, RuntimeWarning)], seen
    finally:
        loop.set_exception_handler(old)


def check_ledger(path, cap, daily):
    with closing(sqlite3.connect(path)) as db:
        totals = {}
        for hour, spent, chat in db.execute("""
                SELECT hour, ROUND(SUM(points),2),
                       ROUND(SUM(CASE WHEN purpose='chat' THEN points ELSE 0 END),2)
                FROM hourly_usage GROUP BY hour"""):
            assert 0 <= spent <= cap and 0 <= chat <= .9 * cap + 1e-9
            totals[hour[:10]] = totals.get(hour[:10], 0) + round(100 * spent)
        for day, calls in db.execute("SELECT day,calls FROM daily_calls WHERE length(day)=10"):
            assert math.isfinite(calls) and 0 <= calls <= daily
            assert totals.pop(day) == round(100 * calls)
        assert not totals
        for attempts, settled, points in db.execute("SELECT attempts,settled,points FROM hourly_usage"):
            assert 0 <= settled <= attempts and math.isfinite(points) and points >= 0


class Conservation(unittest.TestCase):
    def test_replay_after_midnight_and_overage(self):
        with TemporaryDirectory() as tmp, patch.object(ledger, "setting", return_value=10):
            path = Path(tmp) / "ledger.db"
            hour = "2026-12-31 23"
            chat, priority = (hour, "chat", HELIUM), (hour, "structured", HELIUM)
            self.assertTrue(ledger.reserve_paid_call(path, 10, meter=chat, cost=4, reservation_id="first"))
            self.assertTrue(ledger.reserve_paid_call(path, 10, meter=chat, cost=4, reservation_id="second"))
            self.assertFalse(ledger.reserve_paid_call(path, 10, meter=chat, reservation_id="first"))
            self.assertTrue(ledger.reserve_paid_call(path, 10, meter=priority, cost=1))
            self.assertTrue(ledger.reserve_paid_call(path, 10, meter=("2027-01-01 00", "chat", HELIUM)))
            usage = NS(prompt_token_count=1, total_token_count=2)

            def settle(_):
                ledger.settle_text(path, hour[:10], 4, HELIUM, usage, meter=chat, reservation_id="first")

            with ThreadPoolExecutor(8) as pool:
                list(pool.map(settle, range(16)))
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT points,settled FROM hourly_usage "
                                            "WHERE hour=? AND purpose='chat'", (hour,)).fetchone(), (4.01, 1))
            ledger.settle_text(path, hour[:10], 4, HELIUM, NS(prompt_token_count=1, total_token_count=5000),
                               meter=chat, reservation_id="second")
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT points,settled FROM hourly_usage "
                                            "WHERE hour=? AND purpose='chat'", (hour,)).fetchone(), (9, 2))
            check_ledger(path, 10, 10)

    def test_legacy_replay_and_atomic_failure(self):
        with TemporaryDirectory() as tmp, patch.object(ledger, "setting", return_value=10):
            path = Path(tmp) / "db"
            day = "2026-12-31"
            key = (day + " 23", "chat", HELIUM)
            self.assertFalse(ledger.reserve_paid_call(path, 10, day="2027-01-01", meter=key))
            self.assertTrue(ledger.reserve_paid_call(path, 10, cost=5, meter=key))
            usage = NS(prompt_token_count=1, total_token_count=2)
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TRIGGER locked BEFORE UPDATE ON daily_calls BEGIN "
                           "SELECT RAISE(ABORT,'abort'); END")
                with self.assertRaises(sqlite3.IntegrityError):
                    ledger.settle_text(path, day, 5, HELIUM, usage, meter=key)
                self.assertEqual(db.execute("SELECT settled FROM hourly_usage").fetchone()[0], 0)
                db.execute("DROP TRIGGER locked")
            for cost in (float("nan"), -1, float("inf"), 5, 5):
                ledger.settle_text(path, day, cost, HELIUM, usage, meter=key)
            check_ledger(path, 10, 10)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT points,settled FROM hourly_usage").fetchone(), (.01, 1))

    def test_mixed_writers_and_locked_database(self):
        with TemporaryDirectory() as tmp, patch.object(ledger, "setting", return_value=10):
            path = Path(tmp) / "db"
            def take(i):
                meter = ("2026-12-31 23", "structured" if i % 8 == 0 else "chat", HELIUM)
                try:
                    return ledger.reserve_paid_call(path, 100, meter=meter, cost=.5)
                except ledger.HourlyBudgetExhausted:
                    return False

            with ThreadPoolExecutor(16) as pool:
                self.assertEqual(sum(pool.map(take, range(32))), 20)
            connect = sqlite3.connect
            with closing(connect(path)) as db, patch.object(
                    ledger.sqlite3, "connect", lambda p, timeout: connect(p, timeout=0)):
                db.execute("BEGIN IMMEDIATE")
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    take(1)
                db.rollback()
            check_ledger(path, 10, 100)


class Interleavings(unittest.IsolatedAsyncioTestCase):
    async def test_receipt_cancellation_and_double_cancel_during_cleanup(self):
        with monitor():
            for wait_receipt in (False, True):
                sending, closing_sender, done = asyncio.Event(), asyncio.Event(), asyncio.Event()
                ws = object()
                release = asyncio.Event()

                async def send(*args):
                    sending.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        closing_sender.set()
                        await release.wait()
                        done.set()

                async def job():
                    await sending.wait()
                    if wait_receipt:
                        await finish_progress(ws, "private", 2)

                task = asyncio.create_task(with_progress(job(), send, ws, "private", 0, 2, delay=0))
                await asyncio.wait_for(sending.wait(), 2)
                if wait_receipt:
                    task.cancel()
                await asyncio.wait_for(closing_sender.wait(), 2)
                task.cancel()
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertTrue(done.is_set())
            await asyncio.sleep(0)

    async def test_cancelled_sqlite_waiter_cannot_debit_later(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "db"
            entered, exited = Event(), Event()
            original = ledger.reserve_paid_call

            def reserve(_path, limit, **kwargs):
                entered.set()
                try:
                    return original(path, limit, **kwargs)
                finally:
                    exited.set()

            settings = dict(GEMINI_RESEARCH_PAID_API_KEY="mock", GEMINI_PAID_DAILY_POINTS=100)
            bot = NS(RESEARCH_PAID_ENABLED=True, gemini_content_config=dict)
            with closing(sqlite3.connect(path)) as db, patch.object(ledger, "reserve_paid_call", reserve), \
                    patch.object(ledger, "setting", settings.get):
                db.execute("BEGIN IMMEDIATE")
                t = asyncio.create_task(ledger.generate_paid(bot, HELIUM, "test", {}, "text-fallback"))
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                t.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await t
                db.rollback()
                self.assertTrue(await asyncio.to_thread(exited.wait, 2))
                self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='daily_calls'").fetchall())

    async def test_cancel_at_each_gate_and_during_backoff(self):
        for gate in ("free", "budget", "budget-chat", "budget-json", "mimo", "backoff"):
            hit = asyncio.Event()

            async def hold(*args, **kwargs):
                hit.set()
                await asyncio.Event().wait()

            async def reject(*args, **kwargs):
                raise ServerDisconnectedError()

            async def retry_delay(seconds):
                self.assertIsNone(mimo_deadline.get())
                await hold()

            route = GeminiRoute(client(hold if gate == "free" else reject),
                                NS(call_mimo_direct_question=reject if gate == "backoff" else hold))
            route.cooldown[gate] = 0
            if gate != "free":
                route.cooldown["free"] = math.inf
            if gate in ("mimo", "backoff"):
                route.cooldown["budget"] = math.inf
            config = {"response_mime_type": "application/json"} if gate == "budget-json" else {}
            observed = []

            async def run():
                try:
                    await route.generate_content(model=HELIUM, contents="test", config=config)
                finally:
                    observed.append((mimo_deadline.get(), passive_turn.get()))

            with patch.object(ledger, "generate_paid", hold), patch("gemini_route.asyncio.sleep", retry_delay):
                task = asyncio.create_task(run())
                await asyncio.wait_for(hit.wait(), 2)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertEqual(observed, [(None, False)])
            self.assertFalse(route._probing)

    async def test_passive_does_not_take_interactive_probe(self):
        async def free(**kwargs):
            self.assertFalse(passive_turn.get())
            return NS(text="available")

        async def fallback(*args):
            return "fallback"

        route = GeminiRoute(client(free), NS(call_mimo_direct_question=fallback))
        route.cooldown["free"] = 0
        state = passive_turn.set(True)
        try:
            with patch.object(ledger, "generate_paid") as paid:
                self.assertEqual((await route.generate_content(model=HELIUM, contents="x")).text, "fallback")
                paid.assert_not_called()
        finally:
            passive_turn.reset(state)
        self.assertEqual((await route.generate_content(model=HELIUM, contents="x")).text, "available")
        self.assertFalse(route._probing)

    async def test_late_response_cannot_escape_parent_deadline(self):
        now = 10
        async def late(*args):
            nonlocal now
            self.assertEqual(mimo_deadline.get(), 11)
            now = 12
            return "late"

        route = GeminiRoute(client(None), NS(call_mimo_direct_question=late))
        parent = mimo_deadline.set(11)
        try:
            with patch("gemini_route.time", NS(monotonic=lambda: now)), self.assertRaises(TimeoutError):
                await route.generate_content(model=HELIUM, contents="text")
            self.assertEqual(mimo_deadline.get(), 11)
        finally:
            mimo_deadline.reset(parent)

    async def test_hourly_and_daily_denials_do_not_poison_next_period(self):
        clock = ["2026-12-31 23"]
        async def fail(**kwargs):
            raise ValueError

        async def fallback(*args):
            return "fallback"

        for error in (ledger.HourlyBudgetExhausted, ledger.PaidBudgetExhausted):
            clock[0] = "2026-12-31 23"
            route = GeminiRoute(client(fail), NS(call_mimo_direct_question=fallback))
            with patch.object(ledger, "meter_key", side_effect=lambda *a: (clock[0], *a)), \
                    patch.object(ledger, "generate_paid", side_effect=[error(), NS(text="fresh")]):
                self.assertEqual((await route.generate_content(model=HELIUM, contents="x")).text, "fallback")
                clock[0] = "2027-01-01 00"
                self.assertEqual((await route.generate_content(model=HELIUM, contents="x")).text, "fresh")


class SeededChaos(unittest.TestCase):
    def test_seeded_interleavings(self):
        asyncio.run(self.exercise())

    async def exercise(self):
        rng = ContextVar("scenario_rng")
        with TemporaryDirectory() as tmp, monitor(), patch("builtins.print", lambda *a, **kw: None):
            for seed in range(64):
                with self.subTest(seed=seed), patch.object(ledger, "setting", return_value=10):
                    path = Path(tmp) / str(seed)
                    now = ["2026-12-31 22"]
                    hours = [now[0], "2026-12-31 23", "2027-01-01 00"]
                    calls = []
                    restored = []
                    live = set()

                    async def jitter():
                        for _ in range(rng.get().randrange(1, 4)):
                            await asyncio.sleep(0)

                    async def free(**kwargs):
                        await jitter()
                        fault = rng.get().choice([transient(429), transient(503), TimeoutError(),
                                                  ServerDisconnectedError(), ValueError(), None])
                        if fault:
                            raise fault
                        return NS(text="{}")

                    async def paid(bot, model, prompt, opts, purpose):
                        calls.append(passive_turn.get())
                        label = "structured" if opts.get("response_mime_type") else "chat"
                        meter = (now[0], label, model)
                        attempt = str(len(calls))
                        if not ledger.reserve_paid_call(path, 15, cost=2, meter=meter, reservation_id=attempt):
                            raise ledger.PaidBudgetExhausted()
                        await jitter()
                        usage = NS(prompt_token_count=10, total_token_count=rng.get().randrange(11, 900))
                        ledger.settle_text(path, meter[0][:10], 2, model, usage,
                                           meter=meter, reservation_id=attempt)
                        return NS(text="{}")

                    async def fallback(*args):
                        await jitter()
                        return "{}"

                    async def notice(*args):
                        live.add(asyncio.current_task())
                        try:
                            await asyncio.sleep(0)
                        finally:
                            live.remove(asyncio.current_task())

                    route = GeminiRoute(client(free), NS(call_mimo_direct_question=fallback))
                    if seed % 2:
                        route.cooldown["free"] = 0
                    if seed % 3 == 0:
                        route.cooldown["budget"] = 0
                        route.cooldown["budget-chat"] = route.cooldown["budget-json"] = 0
                    # Include one known baseline charge even if every paid probe is cancelled.
                    ledger.reserve_paid_call(path, 15, cost=.1, meter=(now[0], "chat", HELIUM))

                    async def turn(index):
                        rng.set(random.Random(64 * seed + index))
                        state = passive_turn.set(index % 4 == 0)
                        config = {"response_mime_type": "application/json"} if index % 4 == 1 else {}
                        content = [NS(inline_data=b"fixture")] if index % 4 == 2 else "test"
                        try:
                            return await route.generate_content(
                                model=HYDROGEN if index % 2 else HELIUM, contents=content, config=config)
                        except (RuntimeError, TimeoutError, ValueError, ConnectionError):
                            if index % 4 != 2:
                                raise
                        finally:
                            passive_turn.reset(state)
                            restored.append((mimo_deadline.get(), passive_turn.get()))

                    with patch.object(ledger, "generate_paid", paid), patch.object(
                            ledger, "meter_key", side_effect=lambda *a: (now[0], *a)):
                        tasks = [asyncio.create_task(with_progress(turn(i), notice, delay=0))
                                 for i in range(16 + seed % 17)]
                        controller = random.Random(seed)
                        for tick in range(8):
                            await asyncio.sleep(0)
                            now[0] = hours[min(2, tick // 3)]
                            if controller.randrange(2):
                                controller.choice(tasks).cancel()
                        replies = await asyncio.gather(*tasks, return_exceptions=True)
                    for result in replies:
                        if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                            raise result
                    self.assertFalse(route._probing)
                    self.assertFalse(any(calls))
                    self.assertFalse(live)
                    self.assertEqual(restored, [(None, False)] * len(tasks))
                    self.assertIsNone(mimo_deadline.get())
                    self.assertFalse(passive_turn.get())
                    check_ledger(path, 10, 15)
