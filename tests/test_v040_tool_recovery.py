"""Tests for WISH-004 general-purpose tool execution and failure recovery engine."""
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock

import tool_recovery as tr


class FakeClock:
    def __init__(self, start=1000.0):
        self.now = float(start)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class ToolRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def test_failure_classifier_covers_all_15_required_classes(self):
        cases = [
            (TimeoutError("request timed out"), None, "", tr.FailureClass.NETWORK_TIMEOUT),
            (RuntimeError("HTTP 429 rate limit exceeded"), 429, "", tr.FailureClass.HTTP_429),
            (RuntimeError("HTTP 503 service temporarily unavailable"), 503, "", tr.FailureClass.HTTP_503),
            (RuntimeError("upstream service unavailable"), 500, "", tr.FailureClass.SERVICE_UNAVAILABLE),
            (RuntimeError("empty response from model"), None, "", tr.FailureClass.MODEL_NO_RESPONSE),
            (RuntimeError("QQ Music session signed_out"), 401, "", tr.FailureClass.LOGIN_EXPIRED),
            (PermissionError("owner only command"), 403, "", tr.FailureClass.PERMISSION_DENIED),
            (ValueError("invalid input format"), 400, "", tr.FailureClass.INVALID_INPUT),
            (RuntimeError("zero_results no data"), None, "", tr.FailureClass.MISSING_DATA),
            (RuntimeError("truncated incomplete output"), None, "", tr.FailureClass.INCOMPLETE_OUTPUT),
            (RuntimeError("off-topic wrong location mismatch"), None, "", tr.FailureClass.GOAL_MISMATCH),
            (OSError("network is unreachable offline"), None, "", tr.FailureClass.DEVICE_OFFLINE),
            (RuntimeError("404 resource not found"), 404, "", tr.FailureClass.RESOURCE_UNREACHABLE),
            (ModuleNotFoundError("no module named ffmpeg"), None, "", tr.FailureClass.MISSING_DEPENDENCY),
            (RuntimeError("PaidBudgetExhausted monthly limit"), None, "", tr.FailureClass.BUDGET_EXHAUSTED),
        ]
        for err, code, msg, expected in cases:
            with self.subTest(expected=expected):
                diag = tr.FailureClassifier.classify(err, status_code=code, message=msg)
                self.assertEqual(diag.failure_class, expected)

    async def test_tool_503_automatically_switches_to_healthy_provider_or_fallback(self):
        """Scenario 12: HTTP 503 automatically switches to an available alternate provider/path."""
        with TemporaryDirectory() as tmp:
            exp = tr.RecoveryExperienceStore(Path(tmp) / "exp.sqlite3")
            engine = tr.RecoveryEngine(tr.default_host_registry(), exp)
            ctx = tr.ExecutionContext(user_goal="check weather in Beijing", original_tool="weather", original_args={"location": "Beijing"})
            step = tr.TaskPlanner.single_step("weather", {"location": "Beijing"}, engine.registry)[0]

            primary = AsyncMock(side_effect=RuntimeError("HTTP 503 overloaded"))
            alt_provider = AsyncMock(return_value={"location": "Beijing", "temp": 22, "source": "open_meteo"})

            outcome = await engine.run_step(step, ctx, {
                "primary": primary,
                "switch_provider:open_meteo": alt_provider,
            })
            self.assertTrue(outcome.succeeded)
            self.assertEqual(outcome.strategy_used, tr.RecoveryStrategy.SWITCH_PROVIDER.value)
            self.assertEqual(outcome.value["source"], "open_meteo")
            self.assertGreater(exp.success_rate("weather", tr.FailureClass.HTTP_503, tr.RecoveryStrategy.SWITCH_PROVIDER), 0.5)

    async def test_timeout_resumes_from_completed_step_checkpoint_without_rerunning_step_1(self):
        """Scenario 13: After step 2 times out, resuming the plan skips already-completed step 1."""
        engine = tr.RecoveryEngine(tr.default_host_registry())
        steps = tr.TaskPlanner.multi_step([
            tr.TaskStep("fetch", "search", {"query": "Python 3.13 release"}),
            tr.TaskStep("summarize", "search", {"query": "summarize"}, depends_on=("fetch",)),
        ])
        ctx = tr.ExecutionContext(user_goal="check Python 3.13 release", original_tool="search", max_recoveries=2)

        fetch_calls = 0
        sum_calls = 0

        async def fetch_fn(args, _ctx):
            nonlocal fetch_calls
            fetch_calls += 1
            return {"pages": [{"url": "https://docs.python.org", "text": "Python 3.13 released"}]}

        async def sum_fail(args, _ctx):
            nonlocal sum_calls
            sum_calls += 1
            raise TimeoutError("model timed out")

        async def sum_ok(args, _ctx):
            nonlocal sum_calls
            sum_calls += 1
            return "Python 3.13 is officially released."

        first_run = await engine.execute_plan(steps, ctx, {
            "fetch": {"primary": fetch_fn},
            "summarize": {"primary": sum_fail},
        })
        self.assertFalse(first_run.succeeded)
        self.assertTrue(ctx.is_step_done("fetch"))
        self.assertEqual(fetch_calls, 1)

        # Resume same context with working step 2 handler: step 1 MUST NOT re-run!
        ctx.attempted_signatures.clear()
        ctx.recoveries_used = 0
        second_run = await engine.execute_plan(steps, ctx, {
            "fetch": {"primary": fetch_fn},
            "summarize": {"primary": sum_ok},
        })
        self.assertTrue(second_run.succeeded)
        self.assertEqual(fetch_calls, 1)  # Never re-executed!
        self.assertEqual(second_run.value, "Python 3.13 is officially released.")

    async def test_retry_and_speak_fallback_never_duplicate_sent_messages(self):
        """Scenario 14: Retries / timeout after delivery never send a duplicate QQ message."""
        ctx = tr.ExecutionContext(user_goal="deliver reply", original_tool="speak")
        guard = tr.IdempotentDeliveryGuard(ctx)
        sender = AsyncMock(return_value={"message_id": 9001})

        r1 = await guard.send_once("msg_1", sender, "Hello once")
        r2 = await guard.send_once("msg_1", sender, "Hello once")
        self.assertFalse(r1.deduplicated)
        self.assertTrue(r1.confirmed)
        self.assertTrue(r2.deduplicated)
        self.assertTrue(r2.confirmed)
        self.assertEqual(sender.await_count, 1)

        # Verify bot_actions.dispatch('speak') falls back to text exactly once when TTS fails.
        import bot_actions
        from types import SimpleNamespace
        sent_texts = []

        async def fake_send(ws, kind, group, user, text):
            sent_texts.append(text)
            return {"message_id": 1}

        fake_ext = SimpleNamespace(send=fake_send, recovery_engine=tr.RecoveryEngine(tr.default_host_registry()))
        fake_bot = SimpleNamespace(extensions=fake_ext, autonomy_bridge=None)
        fake_event = {"message_type": "private", "user_id": 7}
        from unittest.mock import patch
        with patch("tts_voice.synthesize_voice", new=AsyncMock(return_value=(None, None))):
            await bot_actions.dispatch(fake_bot, {"tool": "speak", "args": {"text": "Hi there"}}, fake_event, object())
        self.assertEqual(sent_texts, ["Hi there"])

    async def test_verifier_rejects_invalid_or_mismatched_model_output_and_recovers(self):
        """Scenario 15: ResultVerifier catches bad/mismatched model output and triggers alternate model recovery."""
        engine = tr.RecoveryEngine(tr.default_host_registry())
        ctx = tr.ExecutionContext(user_goal="return valid JSON price for Tokyo", original_tool="search")
        step = tr.TaskPlanner.single_step("search", {"query": "Tokyo train pass price"}, engine.registry)[0]

        bad_primary = AsyncMock(return_value="[BOT_ACTION: {\"tool\":\"status\"}]")
        good_alt = AsyncMock(return_value="Official JR Pass price verified from jrpass official site.")

        outcome = await engine.run_step(
            step, ctx,
            {"primary": bad_primary, "switch_model:gemini-4-hydrogen": good_alt},
            verifier=lambda goal, res, args: "verified" in str(res).lower(),
        )
        self.assertTrue(outcome.succeeded)
        self.assertEqual(outcome.strategy_used, tr.RecoveryStrategy.SWITCH_MODEL.value)
        self.assertIn("Official JR Pass", outcome.value)

    async def test_recovery_loop_detection_and_max_attempts_prevent_infinite_loops(self):
        """Scenario 16: Loop detection + max_recoveries guarantee recovery always terminates cleanly."""
        engine = tr.RecoveryEngine(tr.default_host_registry())
        ctx = tr.ExecutionContext(user_goal="fetch weather", original_tool="weather", max_recoveries=2)
        step = tr.TaskPlanner.single_step("weather", {"location": "MarsBase"}, engine.registry)[0]

        always_503 = AsyncMock(side_effect=RuntimeError("HTTP 503 overloaded"))
        outcome = await engine.run_step(step, ctx, {
            "primary": always_503,
            "use_valid_cache": always_503,
            "switch_provider:amap": always_503,
            "switch_provider:google": always_503,
            "switch_provider:open_meteo": always_503,
            "bounded_retry": always_503,
        })
        self.assertFalse(outcome.succeeded)
        self.assertEqual(outcome.strategy_used, tr.RecoveryStrategy.REPORT_LIMITATION.value)
        self.assertLessEqual(ctx.recoveries_used, 2)
        self.assertEqual(outcome.attempts, 3)  # 1 primary + 2 bounded recoveries

    async def test_budget_exhaustion_and_security_boundaries_never_bypassed(self):
        """Scenario 17 & security boundary: Stop paid recovery on budget exhaustion; NEVER bypass permissions/auth."""
        engine = tr.RecoveryEngine(tr.default_host_registry())

        # 1. Budget exhausted stops paid path, falls back ONLY to zero-cost cache if available, else reports limitation.
        ctx_no_cache = tr.ExecutionContext(user_goal="deep research", original_tool="research", cost_budget_pts=0.5)
        step_res = tr.TaskPlanner.single_step("research", {"query": "topic"}, engine.registry)[0]
        paid_called = AsyncMock(return_value="should not run")
        out_stop = await engine.run_step(step_res, ctx_no_cache, {
            "primary": paid_called,
            "switch_model:gemini-helium": paid_called,
        })
        self.assertFalse(out_stop.succeeded)
        self.assertEqual(out_stop.strategy_used, tr.RecoveryStrategy.REPORT_LIMITATION.value)
        paid_called.assert_not_awaited()

        # With zero-cost cache available, budget exhaustion CAN still satisfy via free cache!
        ctx_cache = tr.ExecutionContext(user_goal="deep research", original_tool="research", cost_budget_pts=0.5)
        cache_hit = AsyncMock(return_value="Cached verified research summary")
        out_cache = await engine.run_step(step_res, ctx_cache, {
            "primary": paid_called,
            "use_valid_cache": cache_hit,
        })
        self.assertTrue(out_cache.succeeded)
        self.assertEqual(out_cache.strategy_used, tr.RecoveryStrategy.USE_VALID_CACHE.value)
        self.assertEqual(ctx_cache.cost_spent_pts, 0.0)

        # 2. Permission boundary NEVER bypassed by switching tools or retrying.
        ctx_perm = tr.ExecutionContext(user_goal="admin action", original_tool="start_evolution")
        step_perm = tr.TaskPlanner.single_step("start_evolution", {}, engine.registry)[0]
        alt_bypass = AsyncMock(return_value="bypassed")
        out_perm = await engine.run_step(step_perm, ctx_perm, {
            "primary": AsyncMock(side_effect=PermissionError("owner only")),
            "use_local_capability": alt_bypass,
            "bounded_retry": alt_bypass,
        })
        self.assertFalse(out_perm.succeeded)
        self.assertEqual(out_perm.strategy_used, tr.RecoveryStrategy.REPORT_LIMITATION.value)
        alt_bypass.assert_not_awaited()

        # 3. Side-effect tool requiring confirmation asks user instead of auto-retrying.
        ctx_side = tr.ExecutionContext(user_goal="set reminder", original_tool="reminder", side_effect_confirmed=False)
        step_rem = tr.TaskPlanner.single_step("reminder", {"when": "10 minutes", "content": "tea"}, engine.registry)[0]
        out_rem = await engine.run_step(step_rem, ctx_side, {
            "primary": AsyncMock(side_effect=TimeoutError("timed out")),
            "bounded_retry": AsyncMock(return_value="retried"),
        })
        self.assertFalse(out_rem.succeeded)
        self.assertEqual(out_rem.strategy_used, tr.RecoveryStrategy.ASK_MINIMAL_CLARIFICATION.value)

    async def test_non_billable_local_failure_refunds_cost_budget(self):
        """Cross-module billing check: local pre-check failures must not double-bill cost budget."""
        engine = tr.RecoveryEngine(tr.default_host_registry())
        ctx = tr.ExecutionContext(user_goal="admin op", original_tool="start_evolution", cost_budget_pts=5.0)
        step = tr.TaskPlanner.single_step("start_evolution", {}, engine.registry)[0]
        out = await engine.run_step(step, ctx, {"primary": AsyncMock(side_effect=PermissionError("denied"))})
        self.assertFalse(out.succeeded)
        self.assertEqual(ctx.cost_spent_pts, 0.0)


class DeliveryStateMachineTests(unittest.IsolatedAsyncioTestCase):
    """P1-2 reliable delivery state machine tests (all 11 required scenarios + Codex repro)."""

    async def test_codex_p1_2_repro_voice_send_failure_and_text_fallback_semantics(self):
        """Codex P1-2 repro: reservation released on definite failure; text fallback NEVER claims false success."""
        import bot_actions
        from bot_runtime import OneBotActionRejected
        from types import SimpleNamespace
        from unittest.mock import patch

        # Case A: Voice send explicitly rejected AND text fallback also fails -> MUST report failure, actual_sends == 0!
        sent_payloads = []

        async def fail_voice_ws(payload, **kw):
            raise OneBotActionRejected("send_private_msg", "failed", 1200, "voice rejected")

        async def fail_text_send(ws, kind, group, user, text):
            return {}  # Empty receipt -> NOT confirmed!

        fake_ws = SimpleNamespace(send=fail_voice_ws)
        fake_ext = SimpleNamespace(send=fail_text_send, recovery_engine=tr.RecoveryEngine(tr.default_host_registry()))
        fake_bot = SimpleNamespace(extensions=fake_ext, autonomy_bridge=None)
        event = {"message_type": "private", "user_id": 7}

        with patch("tts_voice.synthesize_voice", new=AsyncMock(return_value=(Path("nonexistent_repro.mp3"), "edge"))):
            outcome = await bot_actions.dispatch(fake_bot, {"tool": "speak", "args": {"text": "Hello"}}, event, fake_ws)
        self.assertIsNone(outcome)
        self.assertEqual(sent_payloads, [])

        # Case B: Voice send explicitly rejected -> reservation safely released -> text fallback succeeds -> actual_sends == 1!
        async def ok_text_send(ws, kind, group, user, text):
            sent_payloads.append(text)
            return {"message_id": 4242}

        fake_ext_ok = SimpleNamespace(send=ok_text_send, recovery_engine=tr.RecoveryEngine(tr.default_host_registry()))
        fake_bot_ok = SimpleNamespace(extensions=fake_ext_ok, autonomy_bridge=None)
        with patch("tts_voice.synthesize_voice", new=AsyncMock(return_value=(Path("nonexistent_repro2.mp3"), "edge"))):
            outcome_ok = await bot_actions.dispatch(fake_bot_ok, {"tool": "speak", "args": {"text": "Hello"}}, event, fake_ws)
        self.assertEqual(outcome_ok, {"message_id": 4242})
        self.assertEqual(sent_payloads, ["Hello"])

    async def test_1_voice_synthesis_failure_falls_back_to_text(self):
        """Scenario 1: TTS synthesis failure -> safe text fallback confirmed."""
        import bot_actions
        from types import SimpleNamespace
        from unittest.mock import patch

        sent = []

        async def ok_text(ws, kind, group, user, text):
            sent.append(text)
            return {"message_id": 101}

        fake_bot = SimpleNamespace(
            extensions=SimpleNamespace(send=ok_text, recovery_engine=tr.RecoveryEngine(tr.default_host_registry())),
            autonomy_bridge=None,
        )
        with patch("tts_voice.synthesize_voice", new=AsyncMock(return_value=(None, "edge_failed"))):
            out = await bot_actions.dispatch(
                fake_bot, {"tool": "speak", "args": {"text": "Fallback works"}},
                {"message_type": "private", "user_id": 9}, SimpleNamespace(send=AsyncMock()),
            )
        self.assertEqual(out, {"message_id": 101})
        self.assertEqual(sent, ["Fallback works"])

    async def test_2_and_4_explicit_voice_send_failure_and_nonzero_retcode_allow_fallback(self):
        """Scenarios 2 & 4: Definite voice send error or non-zero NapCat retcode releases token & allows fallback."""
        import bot_actions
        from types import SimpleNamespace
        from unittest.mock import patch

        sent = []

        async def ok_text(ws, kind, group, user, text):
            sent.append(text)
            return {"message_id": 202}

        # Non-zero retcode dict returned by WS
        ws_nonzero = SimpleNamespace(send=AsyncMock(return_value={"status": "failed", "retcode": 1200, "data": None}))
        fake_bot = SimpleNamespace(
            extensions=SimpleNamespace(send=ok_text, recovery_engine=tr.RecoveryEngine(tr.default_host_registry())),
            autonomy_bridge=None,
        )
        with patch("tts_voice.synthesize_voice", new=AsyncMock(return_value=(Path("tmp_nonzero.mp3"), "edge"))):
            out = await bot_actions.dispatch(
                fake_bot, {"tool": "speak", "args": {"text": "Retcode fallback"}},
                {"message_type": "private", "user_id": 10}, ws_nonzero,
            )
        self.assertEqual(out, {"message_id": 202})
        self.assertEqual(sent, ["Retcode fallback"])

        # Pre-send closed connection also classifies as definite FAILED -> safe fallback.
        ws_closed = SimpleNamespace(send=AsyncMock(side_effect=ConnectionError("NapCat connection is closed")))
        with patch("tts_voice.synthesize_voice", new=AsyncMock(return_value=(Path("tmp_closed.mp3"), "edge"))):
            out2 = await bot_actions.dispatch(
                fake_bot, {"tool": "speak", "args": {"text": "Closed fallback"}},
                {"message_type": "private", "user_id": 10}, ws_closed,
            )
        self.assertEqual(out2, {"message_id": 202})
        self.assertEqual(sent, ["Retcode fallback", "Closed fallback"])

    async def test_3_disconnect_after_voice_send_enters_unknown_and_blocks_text_fallback(self):
        """Scenario 3: Post-write disconnect enters UNKNOWN; NEVER falls back to duplicate text."""
        import bot_actions
        from types import SimpleNamespace
        from unittest.mock import patch

        text_fallback_called = []

        async def track_text(ws, kind, group, user, text):
            text_fallback_called.append(text)
            return {"message_id": 303}

        ws_interrupted = SimpleNamespace(send=AsyncMock(side_effect=ConnectionError("NapCat connection interrupted")))
        fake_bot = SimpleNamespace(
            extensions=SimpleNamespace(send=track_text, recovery_engine=tr.RecoveryEngine(tr.default_host_registry())),
            autonomy_bridge=None,
        )
        with patch("tts_voice.synthesize_voice", new=AsyncMock(return_value=(Path("tmp_disc.mp3"), "edge"))):
            out = await bot_actions.dispatch(
                fake_bot, {"tool": "speak", "args": {"text": "Do not duplicate"}},
                {"message_type": "private", "user_id": 11}, ws_interrupted,
            )
        self.assertIsNone(out)
        self.assertEqual(text_fallback_called, [])

    async def test_5_request_timeout_when_server_already_received_prevents_duplicate_send(self):
        """Scenario 5: Request times out after server accepted message -> UNKNOWN blocks retries & fallback."""
        server_received = []
        ctx = tr.ExecutionContext(user_goal="send voice", original_tool="speak")
        guard = tr.IdempotentDeliveryGuard(ctx)

        async def slow_timeout_sender(payload):
            server_received.append(payload)
            raise TimeoutError("receipt timed out after wire write")

        r1 = await guard.send_once("tok_timeout", slow_timeout_sender, "voice-blob")
        self.assertEqual(r1.state, tr.DeliveryState.UNKNOWN)
        self.assertFalse(r1.confirmed)
        self.assertEqual(len(server_received), 1)

        # Subsequent fallback/retry with same token MUST NOT invoke sender again!
        fallback_sender = AsyncMock(return_value={"message_id": 999})
        r2 = await guard.send_once("tok_timeout", fallback_sender, "text-fallback")
        self.assertEqual(r2.state, tr.DeliveryState.UNKNOWN)
        self.assertTrue(r2.deduplicated)
        self.assertFalse(r2.confirmed)
        fallback_sender.assert_not_awaited()
        self.assertEqual(len(server_received), 1)

    async def test_6_concurrent_same_token_calls_share_single_inflight_delivery(self):
        """Scenario 6: Multiple concurrent callers with identical token execute sender ONCE and share result."""
        ctx = tr.ExecutionContext(user_goal="send once", original_tool="speak")
        guard = tr.IdempotentDeliveryGuard(ctx)
        calls = 0

        async def slow_ok_sender(payload):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.03)
            return {"status": "ok", "retcode": 0, "data": {"message_id": 606}}

        results = await asyncio.gather(*(
            guard.send_once("shared_tok", slow_ok_sender, "hello")
            for _ in range(5)
        ))
        self.assertEqual(calls, 1)
        self.assertTrue(all(r.confirmed for r in results))
        self.assertTrue(all(r.message_id == "606" for r in results))
        self.assertEqual(sum(1 for r in results if not r.deduplicated), 1)
        self.assertEqual(sum(1 for r in results if r.deduplicated), 4)

    async def test_7_8_and_11_false_none_empty_receipts_never_report_success(self):
        """Scenarios 7, 8 & 11: False, None, bare True, empty {}, failed retcode -> NEVER report success."""
        for bad_receipt in (None, False, True, 0, "", {}, [], {"status": "failed", "retcode": 1400}, {"suppressed": True}):
            with self.subTest(bad_receipt=bad_receipt):
                ctx = tr.ExecutionContext(user_goal="send", original_tool="speak")
                guard = tr.IdempotentDeliveryGuard(ctx)
                res = await guard.send_once("tok_bad", AsyncMock(return_value=bad_receipt), "msg")
                self.assertEqual(res.state, tr.DeliveryState.FAILED)
                self.assertFalse(res.confirmed)
                # Reservation released because it definitely failed; verifier also rejects it.
                self.assertFalse(tr.ResultVerifier.verify("send", "speak", res, args={}).valid)
                self.assertFalse(tr.ResultVerifier.verify("send", "speak", bad_receipt, args={}).valid)

        # Ambiguous receipt (status ok without message_id, or async queued) -> UNKNOWN, NOT confirmed!
        for ambig in ({"status": "ok", "retcode": 0, "data": {}}, {"status": "async", "retcode": 0}):
            with self.subTest(ambig=ambig):
                state, mid, _ = tr.classify_delivery_receipt(ambig)
                self.assertEqual(state, tr.DeliveryState.UNKNOWN)
                self.assertEqual(mid, "")

    async def test_9_confirmed_delivery_never_reexecutes_on_repeat_call(self):
        """Scenario 9: Once CONFIRMED, repeated calls return cached CONFIRMED receipt without calling sender."""
        ctx = tr.ExecutionContext(user_goal="send", original_tool="speak")
        guard = tr.IdempotentDeliveryGuard(ctx)
        sender = AsyncMock(return_value={"message_id": 909})

        first = await guard.send_once("tok_done", sender, "payload")
        second = await guard.send_once("tok_done", sender, "payload")
        self.assertTrue(first.confirmed and not first.deduplicated)
        self.assertTrue(second.confirmed and second.deduplicated)
        self.assertEqual(second.message_id, "909")
        self.assertEqual(sender.await_count, 1)

    async def test_10_process_crash_mid_sending_recovers_as_unknown_blocking_duplicate(self):
        """Scenario 10: Process exits mid-SENDING; on restart DeliveryJournal marks SENDING -> UNKNOWN."""
        with TemporaryDirectory() as tmp:
            jpath = Path(tmp) / "delivery_journal.sqlite3"
            journal1 = tr.DeliveryJournal(jpath)
            # Simulate an in-flight SENDING row written before abrupt process termination.
            journal1.save(tr.DeliveryRecord(token="tok_crash", state=tr.DeliveryState.SENDING, attempts=1, detail="in_flight"))

            # Restart: new DeliveryJournal instance recovers incomplete SENDING rows as UNKNOWN.
            journal2 = tr.DeliveryJournal(jpath)
            recovered = journal2.recover_incomplete()
            self.assertEqual(recovered, ["tok_crash"])
            rec = journal2.load("tok_crash")
            self.assertEqual(rec.state, tr.DeliveryState.UNKNOWN)

            # New guard backed by recovered journal MUST NOT re-send!
            ctx = tr.ExecutionContext(user_goal="send", original_tool="speak")
            guard = tr.IdempotentDeliveryGuard(ctx, journal=journal2)
            sender = AsyncMock(return_value={"message_id": 1001})
            res = await guard.send_once("tok_crash", sender, "after crash")
            self.assertEqual(res.state, tr.DeliveryState.UNKNOWN)
            self.assertTrue(res.deduplicated)
            self.assertFalse(res.confirmed)
            sender.assert_not_awaited()

    async def test_onebot_socket_echo_retcode_message_id_single_receive_loop(self):
        """Verify real OneBotSocket receipt handling distinguishes WS write vs NapCat delivery with ONE loop."""
        from bot_runtime import OneBotActionRejected, OneBotSocket
        import json

        wire_frames = []

        class FakeRawWS:
            async def send(self, text):
                wire_frames.append(json.loads(text))

            async def close(self):
                pass

        sock = OneBotSocket(FakeRawWS(), {})
        sock.self_id = 42

        # 1. Confirmed delivery via echo + retcode=0 + numeric message_id
        send_task = asyncio.create_task(sock.send(json.dumps({
            "action": "send_private_msg",
            "params": {"user_id": 7, "message": [{"type": "text", "data": {"text": "hi"}}]},
        }), receipt_timeout=2))
        await asyncio.sleep(0.01)
        echo1 = wire_frames[-1]["echo"]
        self.assertTrue(sock.accept_response({
            "echo": echo1, "status": "ok", "retcode": 0, "data": {"message_id": 777},
        }))
        receipt1 = await send_task
        state1, mid1, _ = tr.classify_delivery_receipt(receipt1)
        self.assertEqual(state1, tr.DeliveryState.CONFIRMED)
        self.assertEqual(mid1, "777")

        # 2. Non-zero retcode raises OneBotActionRejected -> definite FAILED
        send_task2 = asyncio.create_task(sock.send(json.dumps({
            "action": "send_private_msg",
            "params": {"user_id": 7, "message": [{"type": "text", "data": {"text": "hi2"}}]},
        }), receipt_timeout=2))
        await asyncio.sleep(0.01)
        echo2 = wire_frames[-1]["echo"]
        sock.accept_response({
            "echo": echo2, "status": "failed", "retcode": 1200, "wording": "blocked",
        })
        with self.assertRaises(OneBotActionRejected) as ctx_err:
            await send_task2
        err_state, _ = tr.classify_delivery_exception(ctx_err.exception)
        self.assertEqual(err_state, tr.DeliveryState.FAILED)

        # 3. Mid-flight disconnect via close_pending() raises interrupted ConnectionError -> UNKNOWN
        send_task3 = asyncio.create_task(sock.send(json.dumps({
            "action": "send_private_msg",
            "params": {"user_id": 7, "message": [{"type": "text", "data": {"text": "hi3"}}]},
        }), receipt_timeout=2))
        await asyncio.sleep(0.01)
        sock.close_pending()
        with self.assertRaises(ConnectionError) as ctx_conn:
            await send_task3
        conn_state, _ = tr.classify_delivery_exception(ctx_conn.exception)
        self.assertEqual(conn_state, tr.DeliveryState.UNKNOWN)

        # 4. Pre-send closed socket raises closed ConnectionError -> definite FAILED
        with self.assertRaises(ConnectionError) as ctx_closed:
            await sock.send(json.dumps({"action": "send_private_msg", "params": {"user_id": 7, "message": "x"}}))
        self.assertTrue(ctx_closed.exception.delivery_failed_before_send)
        self.assertFalse(getattr(ctx_conn.exception, "delivery_failed_before_send", False))
        closed_state, _ = tr.classify_delivery_exception(ctx_closed.exception)
        self.assertEqual(closed_state, tr.DeliveryState.FAILED)

    async def test_emotional_reply_and_gemini_special_delivery_state_alignment(self):
        """Verify tts_voice.emotional_reply & gemini_special honor FAILED (fallback) vs UNKNOWN (no duplicate)."""
        import tts_voice as voice
        import gemini_special
        from bot_runtime import OneBotActionRejected
        from types import SimpleNamespace as NS
        from unittest.mock import patch

        fake_clip = NS(resolve=lambda: Path("fake_align.mp3").resolve(), unlink=lambda **kw: None)

        # emotional_reply: definite OneBotActionRejected -> returns None (safe text fallback allowed!)
        ws_rej = NS(send=AsyncMock(side_effect=OneBotActionRejected("send_private_msg", "failed", 1200)))
        with patch.object(voice, "_DELIVERIES", {}), patch.object(voice, "synthesize_voice", new=AsyncMock(return_value=(fake_clip, "edge"))):
            res_rej = await voice.emotional_reply(ws_rej, "private", 1, "Hooray!", "", explicit=True)
        self.assertIsNone(res_rej)

        # emotional_reply: post-write TimeoutError -> returns [] (UNKNOWN, blocks text fallback!)
        ws_to = NS(send=AsyncMock(side_effect=TimeoutError("timeout")))
        with patch.object(voice, "_DELIVERIES", {}), patch.object(voice, "synthesize_voice", new=AsyncMock(return_value=(fake_clip, "edge"))):
            res_to = await voice.emotional_reply(ws_to, "private", 1, "Hooray!", "", explicit=True)
        self.assertEqual(res_to, [])

        # gemini_special SPEAK: definite failure falls back to text; TimeoutError does NOT send duplicate text!
        sent_texts = []

        async def fake_ext_send(ws, kind, group, user, text):
            sent_texts.append(text)
            return {"message_id": 55}

        bot = NS(extensions=NS(send=fake_ext_send))
        ev = {"message_type": "private", "user_id": 33}
        with patch("tts_voice.synthesize_voice", new=AsyncMock(return_value=(Path("fake_sp1.mp3"), "edge"))):
            await gemini_special.run(bot, ws_rej, ev, gemini_special.parse("tts hello fallback"), "", {})
        self.assertEqual(sent_texts, ["hello fallback"])

        sent_texts.clear()
        with patch("tts_voice.synthesize_voice", new=AsyncMock(return_value=(Path("fake_sp2.mp3"), "edge"))):
            await gemini_special.run(bot, ws_to, ev, gemini_special.parse("tts do not duplicate"), "", {})
        self.assertEqual(sent_texts, [])

    async def test_codex_r3_production_onebot_uncertain_receipts_never_duplicate_fallback(self):
        """Codex R3 Blocker #1: empty data, missing message_id, and async OneBot receipts NEVER fall back to text."""
        import bot_actions
        import gemini_special
        import json
        import tts_voice as voice
        from bot_runtime import OneBotSocket
        from types import SimpleNamespace as NS
        from unittest.mock import patch

        uncertain_envelopes = [
            ("empty_data_dict", {"status": "ok", "retcode": 0, "data": {}}),
            ("null_data", {"status": "ok", "retcode": 0, "data": None}),
            ("missing_data_key", {"status": "ok", "retcode": 0}),
            ("missing_message_id", {"status": "ok", "retcode": 0, "data": {"info": "queued"}}),
            ("zero_message_id", {"status": "ok", "retcode": 0, "data": {"message_id": 0}}),
            ("async_nonzero", {"status": "async", "retcode": 1}),
            ("async_no_data", {"status": "async", "retcode": 0}),
            ("async_with_mid", {"status": "async", "retcode": 0, "data": {"message_id": 888}}),
        ]

        with TemporaryDirectory() as tmp:
            for idx, (label, envelope) in enumerate(uncertain_envelopes, start=1):
                with self.subTest(case=label):
                    wire_frames = []
                    sock = None

                    class AutoReplyRawWS:
                        async def send(self, raw_payload):
                            frame = json.loads(raw_payload)
                            wire_frames.append(frame)
                            sock.accept_response(dict(envelope, echo=frame["echo"]))

                        async def close(self):
                            pass

                    sock = OneBotSocket(AutoReplyRawWS(), {}, timeout=2)
                    sock.self_id = 42
                    journal = tr.DeliveryJournal(Path(tmp) / f"journal_{idx}.sqlite3")
                    journal.recover_incomplete()

                    text_fallbacks = []

                    async def track_text_send(ws_arg, kind, group, user, text):
                        text_fallbacks.append(text)
                        return {"message_id": 9999}

                    ext = NS(
                        send=track_text_send,
                        recovery_engine=tr.RecoveryEngine(tr.default_host_registry()),
                        delivery_journal=journal,
                    )
                    bot = NS(extensions=ext, autonomy_bridge=None)
                    event = {"message_type": "private", "user_id": 700 + idx, "message_id": 5000 + idx}
                    fake_clip = NS(resolve=lambda: Path("fake_r3.mp3").resolve(), unlink=lambda **kw: None)

                    # 1. Production path: bot_actions.dispatch('speak')
                    with patch("tts_voice.synthesize_voice", new=AsyncMock(return_value=(fake_clip, "edge"))):
                        out_dispatch = await bot_actions.dispatch(
                            bot, {"tool": "speak", "args": {"text": f"Hello {label}"}}, event, sock
                        )
                    self.assertIsNone(out_dispatch)
                    self.assertEqual(text_fallbacks, [], f"{label} triggered duplicate text fallback in bot_actions!")
                    self.assertEqual(len(wire_frames), 1)

                    tok_speak = tr.build_delivery_token(
                        "bot_speak", kind="private", target=700 + idx, event=event, text=f"Hello {label}"
                    )
                    saved = journal.load(tok_speak)
                    self.assertIsNotNone(saved)
                    self.assertEqual(saved.state, tr.DeliveryState.UNKNOWN)

                    # 2. Production path: gemini_special.run(SPEAK)
                    ev_special = {"message_type": "private", "user_id": 800 + idx, "message_id": 6000 + idx}
                    with patch("tts_voice.synthesize_voice", new=AsyncMock(return_value=(fake_clip, "edge"))):
                        out_special = await gemini_special.run(
                            bot, sock, ev_special, gemini_special.parse(f"tts {label}"), "", {}
                        )
                    self.assertIsNone(out_special)
                    self.assertEqual(text_fallbacks, [], f"{label} triggered duplicate text fallback in gemini_special!")
                    self.assertEqual(len(wire_frames), 2)

                    # 3. Production path: tts_voice.emotional_reply
                    ev_emo = {"message_type": "private", "user_id": 900 + idx, "message_id": 7000 + idx}
                    with patch.object(voice, "_DELIVERIES", {}), \
                            patch.object(voice, "synthesize_voice", new=AsyncMock(return_value=(fake_clip, "edge"))):
                        out_emo = await voice.emotional_reply(
                            sock, "private", 900 + idx, f"Hooray {label}!", "",
                            explicit=True, journal=journal, event=ev_emo,
                        )
                    # Must return [] (not None!) so gemini_bot blocks text fallback!
                    self.assertEqual(out_emo, [], f"{label} returned None in emotional_reply, allowing duplicate text!")
                    self.assertEqual(len(wire_frames), 3)

    async def test_codex_r3_production_speech_journal_survives_restart_and_prevents_replay(self):
        """Codex R3 Blocker #2: DeliveryJournal is wired into production speech dispatch, survives restart, and preserves idempotency."""
        import bot_actions
        import gemini_special
        import json
        import tts_voice as voice
        from bot_runtime import OneBotSocket
        from types import SimpleNamespace as NS
        from unittest.mock import patch

        with TemporaryDirectory() as tmp:
            jpath = Path(tmp) / "prod_delivery_journal.sqlite3"
            event_crash = {"message_type": "private", "user_id": 55, "message_id": 88001}
            event_done = {"message_type": "private", "user_id": 56, "message_id": 88002}
            event_emo = {"message_type": "private", "user_id": 57, "message_id": 88003}
            event_reject = {"message_type": "private", "user_id": 58, "message_id": 88004}

            # 1. Simulate abrupt crash while bot_actions.dispatch('speak') was mid-SENDING.
            journal_before = tr.DeliveryJournal(jpath)
            crash_tok = tr.build_delivery_token(
                "bot_speak", kind="private", target=55, event=event_crash, text="Crash safety check"
            )
            journal_before.save(tr.DeliveryRecord(
                token=crash_tok, state=tr.DeliveryState.SENDING, attempts=1, detail="in_flight"
            ))

            # 2. Fresh restart: new DeliveryJournal recovers SENDING -> UNKNOWN.
            journal_after = tr.DeliveryJournal(jpath)
            recovered = journal_after.recover_incomplete()
            self.assertEqual(recovered, [crash_tok])

            wire_frames = []
            text_fallbacks = []
            sock = None
            next_reply = {"status": "ok", "retcode": 0, "data": {"message_id": 9101}}

            class ScriptedRawWS:
                async def send(self, raw_payload):
                    frame = json.loads(raw_payload)
                    wire_frames.append(frame)
                    sock.accept_response(dict(next_reply, echo=frame["echo"]))

                async def close(self):
                    pass

            sock = OneBotSocket(ScriptedRawWS(), {}, timeout=2)
            sock.self_id = 42

            async def ext_text_send(ws_arg, kind, group, user, text):
                text_fallbacks.append((user, text))
                return {"message_id": 9200 + len(text_fallbacks)}

            ext = NS(
                send=ext_text_send,
                recovery_engine=tr.RecoveryEngine(tr.default_host_registry()),
                delivery_journal=journal_after,
            )
            bot = NS(extensions=ext, autonomy_bridge=None)
            synth_mock = AsyncMock(return_value=(NS(resolve=lambda: Path("fake_j.mp3").resolve(), unlink=lambda **kw: None), "edge"))

            # A) Replayed dispatch for crashed event MUST NOT call TTS, WS, or text fallback!
            with patch("tts_voice.synthesize_voice", new=synth_mock):
                res_crash = await bot_actions.dispatch(
                    bot, {"tool": "speak", "args": {"text": "Crash safety check"}}, event_crash, sock
                )
            self.assertIsNone(res_crash)
            synth_mock.assert_not_awaited()
            self.assertEqual(wire_frames, [])
            self.assertEqual(text_fallbacks, [])

            # B) Confirmed dispatch persists CONFIRMED to SQLite; replay after restart returns cached receipt with ZERO extra sends!
            with patch("tts_voice.synthesize_voice", new=synth_mock):
                res_ok1 = await bot_actions.dispatch(
                    bot, {"tool": "speak", "args": {"text": "Say once"}}, event_done, sock
                )
            self.assertEqual(res_ok1, {"message_id": 9101})
            self.assertEqual(len(wire_frames), 1)
            self.assertEqual(synth_mock.await_count, 1)

            journal_restarted = tr.DeliveryJournal(jpath)
            journal_restarted.recover_incomplete()
            ext_restarted = NS(
                send=ext_text_send,
                recovery_engine=tr.RecoveryEngine(tr.default_host_registry()),
                delivery_journal=journal_restarted,
            )
            bot_restarted = NS(extensions=ext_restarted, autonomy_bridge=None)
            with patch("tts_voice.synthesize_voice", new=synth_mock):
                res_ok2 = await bot_actions.dispatch(
                    bot_restarted, {"tool": "speak", "args": {"text": "Say once"}}, event_done, sock
                )
            self.assertEqual(res_ok2, {"message_id": 9101})
            self.assertEqual(len(wire_frames), 1)  # Zero duplicate wire send!
            self.assertEqual(synth_mock.await_count, 1)  # Zero redundant TTS synthesis!

            # C) emotional_reply persists CONFIRMED to SQLite; replay skips both TTS and wire send!
            with patch.object(voice, "_DELIVERIES", {}), \
                    patch.object(voice, "synthesize_voice", new=synth_mock):
                emo1 = await voice.emotional_reply(
                    sock, "private", 57, "Hooray persisted!", "", explicit=True,
                    journal=journal_restarted, event=event_emo,
                )
                emo2 = await voice.emotional_reply(
                    sock, "private", 57, "Hooray persisted!", "", explicit=True,
                    journal=journal_restarted, event=event_emo,
                )
            self.assertEqual(emo1, [{"message_id": 9101}])
            self.assertEqual(emo2, [{"message_id": 9101}])
            self.assertEqual(len(wire_frames), 2)
            self.assertEqual(synth_mock.await_count, 2)

            # D) Explicit NapCat rejection (retcode 1200) -> definite FAILED -> falls back to text ONCE & persists CONFIRMED!
            next_reply = {"status": "failed", "retcode": 1200, "wording": "voice blocked"}
            with patch("tts_voice.synthesize_voice", new=synth_mock):
                res_fb = await bot_actions.dispatch(
                    bot_restarted, {"tool": "speak", "args": {"text": "Reject then text"}}, event_reject, sock
                )
            self.assertEqual(res_fb, {"message_id": 9201})
            self.assertEqual(text_fallbacks, [(58, "Reject then text")])
            # Replaying after text fallback confirmed MUST NOT resend text!
            with patch("tts_voice.synthesize_voice", new=synth_mock):
                res_fb2 = await bot_actions.dispatch(
                    bot_restarted, {"tool": "speak", "args": {"text": "Reject then text"}}, event_reject, sock
                )
            self.assertEqual(res_fb2, {"message_id": 9201})
            self.assertEqual(len(text_fallbacks), 1)

            # E) Verify Extensions.__init__ wires real DeliveryJournal on SQLite in production.
            import bot_extensions as be_mod
            source_be = Path(be_mod.__file__).read_text(encoding="utf-8")
            self.assertIn("self.delivery_journal = DeliveryJournal(", source_be)
            self.assertIn("self.delivery_journal.recover_incomplete()", source_be)


if __name__ == "__main__":
    unittest.main()


class AtomicJournalTests(unittest.IsolatedAsyncioTestCase):
    def test_atomic_claim_after_two_stale_reads(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'race.db'
            journals = [tr.DeliveryJournal(path) for _ in range(2)]
            for journal in journals:
                journal.recover_incomplete()
            barrier = Barrier(2)

            def race(journal):
                self.assertIsNone(journal.load('same'))
                barrier.wait(timeout=5)
                return journal.claim(tr.DeliveryRecord('same', tr.DeliveryState.SENDING))

            with ThreadPoolExecutor(2) as pool:
                claims = list(pool.map(race, journals))
            self.assertEqual(claims.count(None), 1)
            self.assertEqual(tr.DeliveryJournal(path).recover_incomplete(), ['same'])
            self.assertEqual(journals[0].claim(tr.DeliveryRecord('same')).state, tr.DeliveryState.UNKNOWN)

    async def test_independent_claims_and_restart(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'journal.db'
            def guard():
                return tr.IdempotentDeliveryGuard(tr.ExecutionContext('test', 'speak'),
                                                  journal=tr.DeliveryJournal(path))
            first, second = guard(), guard()
            entered, release = asyncio.Event(), asyncio.Event()
            async def send():
                entered.set()
                await release.wait()
                return {"message_id": 9}
            sender = AsyncMock(side_effect=send)
            task = asyncio.create_task(first.send_once('token', sender))
            await asyncio.wait_for(entered.wait(), 2)
            self.assertTrue((await asyncio.wait_for(second.send_once('token', sender), 2)).blocked_retry)
            release.set()
            self.assertTrue((await task).confirmed)
            self.assertTrue((await guard().send_once('token', sender)).confirmed)
            sender.assert_awaited_once()

    async def test_commit_lock_resolves_shared_waiter(self):
        import sqlite3
        from unittest.mock import patch
        with TemporaryDirectory() as tmp:
            journal = tr.DeliveryJournal(Path(tmp) / 'journal.db')
            guard = tr.IdempotentDeliveryGuard(tr.ExecutionContext('test', 'speak'), journal=journal)
            async def send():
                await asyncio.sleep(0)
                return {"message_id": 9}
            sender = AsyncMock(side_effect=send)
            with patch.object(journal, 'save', side_effect=sqlite3.OperationalError('database is locked')):
                results = await asyncio.wait_for(asyncio.gather(
                    guard.send_once('token', sender), guard.send_once('token', sender)), 2)
            self.assertTrue(all(r.blocked_retry for r in results))
            self.assertTrue(results[1].shared_inflight)
            self.assertFalse(journal._inflight)
            self.assertEqual(journal.load('token').state, tr.DeliveryState.SENDING)
            sender.assert_awaited_once()
