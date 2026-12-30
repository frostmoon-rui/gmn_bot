"""Optional boundary between GMN Bot and the independently released runtime."""
import asyncio
import logging
import os
import random
import re
import sqlite3
import time

from bot_actions import parse_action

LOG = logging.getLogger(__name__)
KNOWN_TOOLS = frozenset({"help", "status", "sources", "earthquake", "speak"})
def voice_rate(value):
    try:
        rate = float(value)
    except (TypeError, ValueError):
        return 0.45
    return rate if 0 <= rate <= 1 else 0.0


OUTREACH_VOICE_RATE = voice_rate(os.getenv("GMN_OUTREACH_VOICE_RATE", "0.65"))


def should_send_outreach_voice(text, *, rng=None, rate=None):
    clean = (text or "").strip()
    if not clean or len(clean) > 120 or "http" in clean.lower() or "[CQ:" in clean:
        return False
    effective = OUTREACH_VOICE_RATE if rate is None else max(0.0, min(1.0, float(rate)))
    from tts_voice import policy
    if policy:
        return policy.should_send_outreach_voice(clean, rng=rng, rate=effective)
    if effective <= 0.0:
        return False
    if effective >= 1.0:
        return True
    picker = rng.random if rng is not None else random.random
    return picker() < effective


def enabled(value):
    return str(value).strip().lower() in {"true", "1", "yes", "on"}


class AutonomyBridge:
    def __init__(self, adapter, *, normalize=None, clock=time.monotonic):
        self.adapter = adapter
        self.outreach_arrivals = None
        self.desire_baseline = {}
        self.desire_scores = {}
        self.normalize = normalize or (lambda text: text)
        self.clock = clock
        self.failures = 0
        self.retry_at = 0.0
        self.suspended = False
        self.speech_failures = 0
        self.speech_retry_at = 0.0

    @classmethod
    async def open(cls, switch, database, model, *, normalize=None, owner=0, draw=None, vision=None, **options):
        if not enabled(switch):
            return None
        try:
            from gmn_autonomy import ActiveLearningRuntime
            from gmn_autonomy.adapters.gmn_host_adapter import GmnHostAdapter

            import inspect
            if 'privacy_caller' not in inspect.signature(ActiveLearningRuntime).parameters:
                options.pop('privacy_caller', None)
            if draw is not None:
                from role_bindings import bindings
                sig = inspect.signature(ActiveLearningRuntime).parameters
                if "decision_caller" in sig:
                    if "vision_caller" in sig:
                        options.setdefault("vision_caller", vision)
                    for key, provider in bindings(options.get("review_caller"), draw).items():
                        options.setdefault(key, provider)
            runtime = await ActiveLearningRuntime.open(database, model, **options)
            # The background review has its own deadline, independent of live chat.
            router = getattr(runtime.social, "review_router", None)
            if router is not None and hasattr(router, "timeout"):
                router.timeout = 60
            if hasattr(runtime.social, "passive_decider"):
                from gemini_special import allow_chime
                runtime.social.passive_decider = allow_chime
            if hasattr(runtime.social, 'owner'):
                runtime.social.owner = owner
            return cls(GmnHostAdapter(runtime), normalize=normalize)
        except Exception as error:
            LOG.warning("Autonomy unavailable at startup (%s); continuing with the host", type(error).__name__)
            return None

    async def decide(self, event, text, addressed, *, legacy=None):
        if self.suspended or not addressed or self.clock() < self.retry_at:
            return None
        try:
            text = self.normalize(text.strip())
            if not text:
                return None
            decision = await self.adapter.on_incoming_event(
                event, text, addressed, learn=self.learning_allowed(event, legacy))
            if decision is None:
                self.failures = 0
                return None
            if decision.kind == "tool" and decision.value == "speak":
                # The shortcut has no speech payload. Let the normal parser handle it.
                return None
            if decision.kind == "tool" and decision.value in KNOWN_TOOLS:
                action = parse_action('[BOT_ACTION: {"tool":"'+decision.value+'","args":{}}]')
                if action is None:
                    raise ValueError("Invalid host action")
                result = ("tool", action)
            elif decision.kind == "reply" and isinstance(decision.value, str) and decision.value.strip():
                result = ("reply", decision.value)
            else:
                raise ValueError("Invalid autonomy decision")
            self.failures = 0
            return result
        except sqlite3.OperationalError as error:
            LOG.warning("Autonomy database unavailable for this turn (%s)", type(error).__name__)
            return None
        except Exception as error:
            self.failures += 1
            if self.failures >= 2:
                self.retry_at = self.clock() + 60
            LOG.warning("Autonomy decision fell back to the host (%s)", type(error).__name__)
            return None

    @staticmethod
    def learning_allowed(event, legacy):
        if legacy is None:
            return True
        return not legacy.social.profile(event).get("disabled")

    def _speech_error(self, error):
        if isinstance(error, sqlite3.OperationalError):
            LOG.warning("Autonomy database unavailable for this turn (%s)", type(error).__name__)
            return
        self.speech_failures += 1
        if self.speech_failures >= 2:
            self.speech_retry_at = self.clock() + 60
        LOG.warning("Autonomy conversation fell back (%s)", type(error).__name__)

    async def prepare(self, event, text, recent, *, passive, addressed, legacy):
        if self.suspended or self.clock() < self.speech_retry_at:
            return None
        try:
            async with asyncio.timeout(6.5 if passive else 3.5):
                plan = await self.adapter.prepare(
                    event, text, recent, passive=passive, addressed=addressed,
                    learn=self.learning_allowed(event, legacy))
            return plan
        except TimeoutError:
            return None
        except Exception as error:
            self._speech_error(error)
            return None

    def bubbles(self, text, plan=None, *, group=False, passive=False, request=""):
        if self.suspended or self.clock() < self.speech_retry_at or (plan is not None and not plan.format_text):
            return None
        try:
            from gmn_autonomy.core.conversation import HELP, SERIOUS, phase, render

            if request and (SERIOUS.search(request) or HELP.search(request)):
                return None
            bubbles = render(text, group=group, passive=passive, phase_name=plan.phase if plan else phase(self.adapter.runtime.clock()),
                             bubble_limit=plan.bubble_limit if plan else None)
            self.speech_failures = 0
            return bubbles
        except Exception as error:
            self._speech_error(error)
            return None

    def is_dialogue(self, text):
        return bool(re.match(r"^/?autonomy\s+chat(?:[\s:\uFF1A]|$)", self.normalize(text.strip()), re.I))

    def note_room(self, event, text):
        if self.suspended or self.clock() < self.speech_retry_at:
            return
        try:
            self.adapter.note_room(event, text)
        except Exception as error:
            self._speech_error(error)

    def observe(self, event, text, answer, addressed, legacy):
        if self.suspended or self.clock() < self.speech_retry_at:
            return False
        try:
            return self.adapter.observe(event, text, answer, addressed, self.learning_allowed(event, legacy))
        except Exception as error:
            self._speech_error(error)
            return False

    def scrub_reply(self, event, reply_text, *, plan=None):
        if self.suspended or self.clock() < self.speech_retry_at:
            return reply_text
        try:
            fn = getattr(self.adapter, "scrub_reply", None)
            return fn(event, reply_text, plan=plan) if callable(fn) else reply_text
        except Exception:
            return reply_text

    def note_bot_reply(self, event, reply_text):
        if self.suspended or self.clock() < self.speech_retry_at:
            return
        try:
            fn = getattr(self.adapter, "note_bot_reply", None)
            if callable(fn):
                fn(event, reply_text)
        except Exception:
            pass

    async def consume(self, event, plan):
        try:
            await self.adapter.consume(event, plan)
        except Exception as error:
            self._speech_error(error)

    def privacy_notice(self):
        return self.adapter.runtime.messages["group_privacy"]

    async def forget(self, event):
        try:
            await self.adapter.forget(event)
        except Exception as error:
            LOG.warning("Autonomy privacy change could not complete (%s)", type(error).__name__)

    async def review_once(self, account=None, on_desire_change=None, on_rank_change=None):
        if self.suspended:
            return
        if not account or on_desire_change is None:
            await self.adapter.refresh_review()
            return
        store = getattr(self.adapter.runtime.social.storage, 'desires', None)
        if store is None:
            await self.adapter.refresh_review()
            return
        if account not in self.desire_baseline:
            existing = await asyncio.to_thread(store.ranked, account, time.time(), limit=None)
            self.desire_baseline[account] = {idea['key'] for idea in existing}
            self.desire_scores[account] = {idea['key']: idea['score'] for idea in existing}
        await self.adapter.refresh_review()
        ranked = await asyncio.to_thread(store.ranked, account, time.time(), limit=None)
        scores = {idea['key']: idea['score'] for idea in ranked}
        previous = self.desire_scores[account]
        from auto_evolution import development_due, queue_enabled
        remote = queue_enabled()
        changed = scores != previous if remote else any(
            development_due(previous.get(key, 0), score) for key, score in scores.items())
        if on_rank_change is not None and changed:
            if on_rank_change(account) is False:
                # Retain removals and score decreases until the remote snapshot is accepted.
                scores = previous if remote else {k: min(v, previous.get(k, 0)) for k, v in scores.items()}
        self.desire_scores[account] = scores
        seen = self.desire_baseline[account]
        for idea in ranked:
            if idea['key'] not in seen and await on_desire_change(account, idea):
                seen.add(idea['key'])

    async def review_loop(self, account=lambda: None, on_desire_change=None, on_rank_change=None):
        while True:
            await asyncio.sleep(15)
            try:
                await self.review_once(account(), on_desire_change, on_rank_change)
            except Exception as error:
                LOG.warning("Autonomy conversation review failed (%s)", type(error).__name__)

    async def set_learning(self, event, enabled):
        try:
            await self.adapter.set_learning(event, enabled)
        except Exception as error:
            LOG.warning("Autonomy learning control failed (%s)", type(error).__name__)

    async def set_outreach(self, event, enabled):
        try:
            await self.adapter.set_outreach(event, enabled)
        except Exception as error:
            LOG.warning("Autonomy outreach preference failed (%s)", type(error).__name__)

    async def import_legacy_care(self, state):
        records = []
        for key, record in state.items():
            account, _, peer = key.partition(':private:0:')
            social = record.get('social', {})
            if not account.isdecimal() or not peer.isdecimal() or 'care_enabled' not in social:
                continue
            care = social.get('care_attention', {})
            records.append((int(account), int(peer), bool(social['care_enabled']), social.get('care_due'),
                            care.get('sent', 0), bool(care.get('pending'))))
        if records:
            try:
                await self.adapter.import_legacy_care(records)
            except Exception as error:
                LOG.warning("Existing care preferences could not be imported (%s)", type(error).__name__)

    @staticmethod
    def natural_preference(text):
        from gmn_autonomy.v3 import INVITE, STOP, learn_control

        choice = learn_control(text)
        if choice is not None:
            return "interaction learning on" if choice else "interaction learning off"
        line = text.strip().rstrip("?!\u3002\uFF1F\uFF01.! ")
        if STOP.fullmatch(line):
            return "care follow-ups off"
        if INVITE.search(line):
            return "care follow-ups on"
        return None

    def note_arrival(self, event):
        if self.outreach_arrivals is None or event.get("post_type") != "message":
            return
        kind = event.get("message_type")
        target = event.get("group_id" if kind == "group" else "user_id")
        if target and kind in ("private", "group"):
            self.outreach_arrivals.add((kind, str(target)))

    async def outreach_loop(self, socket, allowed, deliver):
        while True:
            await asyncio.sleep(60)
            ws = socket()
            if self.suspended or not ws or not getattr(ws, "self_id", None):
                continue

            arrivals = self.outreach_arrivals = set()

            def permitted(candidate, ws=ws, arrivals=arrivals):
                return ((candidate.kind, str(candidate.target)) not in arrivals
                        and not self.suspended and socket() is ws
                        and not getattr(ws, "closed", False) and allowed(ws, candidate))

            async def send(candidate, text, ws=ws, permitted=permitted):
                if permitted(candidate):
                    if should_send_outreach_voice(text):
                        try:
                            from tts_voice import synthesize_voice, reserve_voice
                            audio_path = None
                            if reserve_voice(candidate.kind, candidate.target, text.strip(), outreach=True):
                                providers = getattr(getattr(self.adapter, "runtime", None), "capabilities", {})
                                speak = providers.get("edge_tts") or synthesize_voice
                                audio_path, _ = await speak(text.strip())
                        except Exception as error:
                            LOG.warning("Voice synthesis unavailable (%s)", type(error).__name__)
                            audio_path = None
                        if not permitted(candidate):
                            if audio_path is not None:
                                try:
                                    audio_path.unlink(missing_ok=True)
                                except OSError:
                                    pass
                            return None
                        if audio_path is not None:
                            # Only fall back to text on a definite pre-delivery failure or explicit rejection;
                            # never duplicate on timeout/mid-flight disconnect/async/ambiguous receipt.
                            try:
                                receipt = await deliver(ws, candidate, audio_path)
                                from tool_recovery import DeliveryState, classify_delivery_receipt
                                st, _, _ = classify_delivery_receipt(receipt)
                                print("[Outreach voice]", candidate.kind, "confirmed" if st == DeliveryState.CONFIRMED else "unconfirmed")
                            except Exception as error:
                                from tool_recovery import DeliveryState, classify_delivery_exception
                                err_state, _ = classify_delivery_exception(error)
                                if err_state == DeliveryState.FAILED and permitted(candidate):
                                    return await deliver(ws, candidate, text)
                                raise
                            # Keep fallback out of the voice try block: a text failure must not send twice.
                            if st == DeliveryState.FAILED and receipt and permitted(candidate):
                                return await deliver(ws, candidate, text)
                            return receipt
                    return await deliver(ws, candidate, text)

            try:
                await self.adapter.outreach(int(ws.self_id), permitted, send)
            except Exception as error:
                LOG.warning("Autonomy outreach tick failed (%s)", type(error).__name__)
            finally:
                self.outreach_arrivals = None

    async def heartbeat(self):
        while True:
            await asyncio.sleep(60)
            try:
                await self.adapter.heartbeat()
            except Exception as error:
                LOG.warning("Autonomy heartbeat failed (%s)", type(error).__name__)


def _outreach_epoch(connect, candidate):
    """The claim UUID and generated sentence change on retry. The prior settlement does not."""
    import hashlib
    from contextlib import closing

    scope = (candidate.account, candidate.kind, candidate.target)
    with closing(connect()) as db:
        row = db.execute(
            """SELECT COALESCE(s.sent,0) FROM social_pending_delivery p
               LEFT JOIN social_outreach_v3 s USING(bot,kind,owner)
               WHERE p.bot=? AND p.kind=? AND p.owner=?""", scope
        ).fetchone()
    if row is None:
        return None
    return 'outreach:' + hashlib.sha256(repr((*scope, row[0])).encode()).hexdigest()


async def journal_outreach(journal, connect, candidate, sender):
    """Keep one durable identity across voice, fallback text and crash recovery."""
    from tool_recovery import (DeliveryState, ExecutionContext, IdempotentDeliveryGuard,
                               classify_delivery_receipt)

    token = await asyncio.to_thread(_outreach_epoch, connect, candidate)
    if token is None:
        return {'suppressed': True}

    def check(receipt):
        state, mid, detail = classify_delivery_receipt(receipt)
        if state == DeliveryState.FAILED and not (
            isinstance(receipt, dict) and (receipt.get('suppressed') is True
            or receipt.get('status') == 'failed' or receipt.get('retcode', 0) != 0)
        ):
            return DeliveryState.UNKNOWN, '', 'unconfirmed_outreach'
        return state, mid, detail

    guard = IdempotentDeliveryGuard(ExecutionContext('outreach', 'outreach'), journal=journal)
    result = await guard.send_once(token, sender, receipt_checker=check)
    if result.confirmed:
        return {'message_id': result.message_id}
    if result.state == DeliveryState.FAILED:
        return {'status': 'failed'}
    return {'status': 'async'}
