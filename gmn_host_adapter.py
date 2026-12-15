"""Optional boundary between GMN Bot and the independently released runtime."""
import asyncio
import dataclasses
import logging
import os
import random
import re
import sqlite3
import time

from bot_actions import parse_action

LOG = logging.getLogger(__name__)
KNOWN_TOOLS = frozenset({"help", "status", "sources", "earthquake", "speak"})
OUTREACH_VOICE_RATE = max(0.0, min(1.0, float(os.getenv("GMN_OUTREACH_VOICE_RATE", "0.45"))))
PROACTIVE_EMOTION_HINT = (
    "When initiating or continuing proactive Hydrogen care/chat, include gentle emotional warmth, "
    "curiosity, and light playful affection fitting the persona, while keeping it natural and brief."
)


def should_send_outreach_voice(text, *, rng=None, rate=None):
    clean = (text or "").strip()
    if not clean or len(clean) > 120 or "http" in clean.lower() or "[CQ:" in clean:
        return False
    effective = OUTREACH_VOICE_RATE if rate is None else max(0.0, min(1.0, float(rate)))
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
    async def open(cls, switch, database, model, *, normalize=None, owner=0, **options):
        if not enabled(switch):
            return None
        try:
            from gmn_autonomy import ActiveLearningRuntime
            from gmn_autonomy.adapters.gmn_host_adapter import GmnHostAdapter

            runtime = await ActiveLearningRuntime.open(database, model, **options)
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
            async with asyncio.timeout(1.6):
                plan = await self.adapter.prepare(
                    event, text, recent, passive=passive, addressed=addressed,
                    learn=self.learning_allowed(event, legacy))
            if plan is not None and isinstance(getattr(plan, "prompt", None), str):
                if PROACTIVE_EMOTION_HINT not in plan.prompt:
                    updated_prompt = f"{plan.prompt}\n{PROACTIVE_EMOTION_HINT}".strip()
                    if dataclasses.is_dataclass(plan):
                        plan = dataclasses.replace(plan, prompt=updated_prompt)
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
        from auto_evolution import MIN_SCORE
        if on_rank_change is not None and any(score >= MIN_SCORE and score > previous.get(key, 0)
                                              for key, score in scores.items()):
            if on_rank_change(account) is False:
                # Keep the unaccepted score edge while the single runner is busy.
                scores = {k: min(v, previous.get(k, 0)) for k, v in scores.items()}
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

    async def outreach_loop(self, socket, allowed, deliver):
        while True:
            await asyncio.sleep(60)
            ws = socket()
            if self.suspended or not ws or not getattr(ws, "self_id", None):
                continue

            def permitted(candidate, ws=ws):
                return not self.suspended and socket() is ws and not getattr(ws, "closed", False) and allowed(ws, candidate)

            async def send(candidate, text, ws=ws, permitted=permitted):
                if permitted(candidate):
                    if should_send_outreach_voice(text):
                        try:
                            from tts_voice import synthesize_voice, to_cq_record
                            audio_path, _engine = await synthesize_voice(text.strip())
                            if audio_path is not None:
                                delivered = await deliver(ws, candidate, to_cq_record(audio_path))
                                if delivered:
                                    return delivered
                        except Exception as tts_error:
                            LOG.warning("Autonomy voice outreach fell back to text (%s)", type(tts_error).__name__)
                    return await deliver(ws, candidate, text)

            try:
                await self.adapter.outreach(int(ws.self_id), permitted, send)
            except Exception as error:
                LOG.warning("Autonomy outreach tick failed (%s)", type(error).__name__)

    async def heartbeat(self):
        while True:
            await asyncio.sleep(60)
            try:
                await self.adapter.heartbeat()
            except Exception as error:
                LOG.warning("Autonomy heartbeat failed (%s)", type(error).__name__)


_CHINESE_COMMAND = re.compile(r"^/?自主\s*(记忆|回忆|忘记|对话|运行)(?:(?:\s*[:：]\s*|\s+)(.+))?$", re.S)
_CHINESE_OPS = {"记忆": "remember", "回忆": "recall", "忘记": "forget", "对话": "chat", "运行": "run"}
_CHINESE_TOOLS = {"帮助": "help", "状态": "status", "查看来源": "sources", "最新地震": "earthquake", "发语音": "speak"}
LOCAL_MESSAGES = {
    "learning_off": "知道了，已清除这类会话里的已存和自动学习记忆。私聊中执行时也会关闭主动回访。",
    "learning_on": "好，以后的聊天可以继续记了。",
    "outreach_off": "知道了，以后不主动私聊找你。",
    "outreach_on": "好，有合适的事再偶尔来找你聊。",
    "private": "记忆的保存、查看与删除请在私聊使用。",
    "group_privacy": "私聊记忆只在原来的私聊里用。想查看的话，私聊发「自主回忆」就好。",
    "guide": "群里 @ 本喵后可以发「自主对话：问题」或「自主运行 状态」。私聊也可以发「自主记忆：内容」「自主回忆」「自主忘记」。",
    "no_memories": "这段私聊还没有保存过自主记忆。",
    "empty": "请填写简短内容，并避开敏感信息。",
    "saved": "记住了，保留 30 天。",
    "forgot": "已清除这段私聊的自主记忆。",
    "blocked": "可用工具有帮助、状态、查看来源和最新地震。",
}


def normalize_local(text):
    if text.removeprefix("/").strip() == "自主":
        return "autonomy"
    match = _CHINESE_COMMAND.fullmatch(text)
    if not match:
        return text
    operation = _CHINESE_OPS[match[1]]
    value = (match[2] or "").strip()
    if operation == "run":
        value = _CHINESE_TOOLS.get(value, value)
    return f"autonomy {operation}" + (f": {value}" if value else "")


def sensitive_local(text):
    return bool(re.search(r"密码|验证码|身份证|门牌|密钥|家庭住址|手机号", text))
