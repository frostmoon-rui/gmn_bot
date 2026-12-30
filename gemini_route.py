"""Live Gemini policy. No paid retries for metadata probes or non-text requests."""
import asyncio
import json
import time
from contextvars import ContextVar
from collections import Counter, OrderedDict
from model_catalogs import FLASH_RESERVE, flash_candidates
from types import SimpleNamespace

HELIUM = 'gemini-helium'
HYDROGEN = 'gemini-4-hydrogen'
NEON = 'gemini-4-neon'
CHAT_PRIMARY_ORDER = (HELIUM, HYDROGEN)


_failures = OrderedDict()


def announce_failure(key, failed, now=None):
    """Suppress repeated outage notices until recovery or three minutes."""
    if not failed:
        _failures.pop(key, None)
        return False
    now = time.monotonic() if now is None else now
    if now < _failures.get(key, 0):
        return False
    _failures[key] = now + 180
    _failures.move_to_end(key)
    if len(_failures) > 512:
        _failures.popitem(last=False)
    return True


def text_prompt(contents):
    if isinstance(contents, str):
        return contents
    lines = []
    for turn in contents if isinstance(contents, (tuple, list)) else [contents]:
        if isinstance(turn, str):
            lines.append(turn)
            continue
        parts = getattr(turn, 'parts', None) or [turn]
        if any(not isinstance(getattr(p, 'text', None), str) for p in parts):
            return None
        lines.append(str(getattr(turn, 'role', 'user')) + ': ' + ''.join(p.text for p in parts))
    return '\n'.join(lines)


passive_turn = ContextVar("passive_turn", default=False)


def compact_history(contents, prompt):
    """Preserve complete recent turns and the entire current request."""
    if not isinstance(contents, (list, tuple)) or len(contents) < 2 or not prompt:
        return prompt
    if not all(getattr(turn, "role", None) in ("user", "model") for turn in contents):
        return prompt
    if len(prompt) <= 3200 and len(contents) <= 5:
        return prompt
    latest = text_prompt(contents[-1:])
    if not latest or len(latest) > 24000:
        return None
    if len(prompt) > 24000:
        return latest
    for start in range(max(0, len(contents)-5), len(contents)-1):
        if getattr(contents[start], "role", None) != "user":
            continue
        recent = text_prompt(contents[start:])
        if recent and len(recent) <= 3200:
            return recent
    return latest


class RoutedReply:
    """Preserve SDK properties without mutating its response object."""
    def __init__(self, response, provider):
        self.response = response
        self.provider = provider

    def __getattr__(self, name):
        return getattr(self.response, name)


class GeminiRoute:
    def __init__(self, client, bot):
        self.raw, self.bot = client, bot
        self.cooldown = {}
        self.failures = Counter()
        self.stats = Counter()
        self.quota_limited = set()
        self.preferred_flash = {}
        self.aio = SimpleNamespace(models=self, aclose=getattr(client.aio, 'aclose', None))

    def __getattr__(self, name):
        return getattr(self.raw, name)

    def _record(self, key, started, error=None):
        name, kind = key
        status = 'ok' if error is None else type(error).__name__
        self.stats[name, kind, status] += 1
        elapsed = round((time.monotonic() - started) * 1000)
        code = getattr(error, 'code', None) or getattr(error, 'status_code', None)
        print('[Model route]', name, kind, status, code, elapsed, 'ms')
        self.quota_limited.discard(key)
        if error is None:
            self.failures.pop(key, None)
            self.cooldown.pop(key, None)
            return
        if str(code) == '429':
            self.quota_limited.add(key)
            delay = 30
        elif name in FLASH_RESERVE and str(code) in ('403', '404'):
            delay = 600
        elif str(code) in ('500', '502', '503', '504') or isinstance(error, TimeoutError):
            self.failures[key] += 1
            # Give Helium/Hydrogen another chance on the next turn after an isolated outage.
            if name in CHAT_PRIMARY_ORDER and self.failures[key] == 1:
                return
            count = self.failures[key]
            delay = 5 * count if count <= 2 else min(120, 15 * (count - 1))
        else:
            return
        self.cooldown[key] = time.monotonic() + delay

    async def _free(self, name, contents, opts, seconds, check, kind):
        # Avoid SDK retries inside the outer application deadline.
        config = {k: v for k, v in opts.items() if v is not None}
        http = config.get('http_options') or {}
        http = dict(http) if isinstance(http, dict) else vars(http).copy()
        http['retry_options'] = {'attempts': 1}
        config['http_options'] = http
        if (name in CHAT_PRIMARY_ORDER and kind == 'chat' and not config.get('thinking_config')
                and (config.get('max_output_tokens') or 0) <= 2048):
            config['thinking_config'] = {'thinking_level': 'LOW'}
        started = time.monotonic()
        key = name, kind
        try:
            reply = check(await asyncio.wait_for(self.raw.aio.models.generate_content(
                model=name, contents=contents, config=config), seconds))
        except Exception as error:
            self._record(key, started, error)
            raise
        self._record(key, started)
        return reply

    async def generate_content(self, *, model, contents, config=None):
        from paid_gemini import PaidBudgetExhausted, generate_paid
        if model not in (HELIUM, HYDROGEN, NEON):
            raise ValueError('Model outside Gemini 4 policy')
        opts = config if isinstance(config, dict) else vars(config) if config else {}
        structured = opts.get('response_mime_type') == 'application/json'

        def check(reply):
            if getattr(reply, 'function_calls', None):
                return reply
            candidates = getattr(reply, 'candidates', None) or []
            reason = str(getattr(candidates[0], 'finish_reason', '')) if candidates else ''
            if getattr(getattr(reply, 'prompt_feedback', None), 'block_reason', None) or any(
                    flag in reason for flag in ('SAFETY', 'BLOCKLIST', 'PROHIBITED', 'RECITATION')):
                return reply
            if not (reply.text or '').strip():
                raise ValueError('Empty result')
            if structured:
                json.loads(reply.text)
            return reply

        prompt = text_prompt(contents)
        kind = 'media' if prompt is None else ('json' if structured else 'chat')
        if opts.get('response_modalities'):
            return await self._free(model, contents, opts, 7, check, 'generation')
        last_error = None
        is_passive = passive_turn.get()
        free_order = CHAT_PRIMARY_ORDER if model in CHAT_PRIMARY_ORDER else (model,)
        free_timeout = 4 if structured else (6 if is_passive else 8)
        for candidate in free_order:
            if self.cooldown.get((candidate, kind), 0) <= time.monotonic():
                try:
                    reply = await self._free(candidate, contents, opts, free_timeout, check, kind)
                except Exception as error:
                    last_error = error
                else:
                    return reply if candidate == model else RoutedReply(reply, candidate)

        if prompt and len(prompt) > 24000:
            latest = text_prompt(contents[-1:]) if isinstance(contents, (tuple, list)) else prompt
            prompt = latest if latest and len(latest) <= 24000 else None
        options = {k: opts[k] for k in ('system_instruction','temperature','max_output_tokens',
                    'response_mime_type') if opts.get(k) is not None}
        # A quota rejection often affects a whole model family. Try the proven
        # lightweight reserve once, without delaying the 503/timeout route.
        pool = flash_candidates(getattr(self.bot, 'FREE_FLASH_MODELS', ()))
        early = None
        quota = all((name, kind) in self.quota_limited and
                    self.cooldown.get((name, kind), 0) > time.monotonic()
                    for name in free_order)
        if prompt and quota:
            early = next((name for name in pool if 'lite' in name and
                          self.cooldown.get((name, kind), 0) <= time.monotonic()), None)
            if early:
                try:
                    reply = await self._free(early, contents, opts, 4, check, kind)
                except Exception as error:
                    last_error = error
                else:
                    self.preferred_flash[kind] = early
                    return RoutedReply(reply, early)

        paid_prompt = compact_history(contents, prompt) if not structured else prompt
        if paid_prompt and not is_passive:
            for paid_model, paid_label in ((HELIUM, 'paid-helium'), (HYDROGEN, 'paid-hydrogen')):
                paid_key = paid_label, kind
                if self.cooldown.get(paid_key, 0) > time.monotonic():
                    continue
                started = time.monotonic()
                try:
                    reply = check(await asyncio.wait_for(generate_paid(
                        self.bot, paid_model, paid_prompt, options, 'text-fallback'), 10))
                except PaidBudgetExhausted as error:
                    self._record(paid_key, started, error)
                    break
                except Exception as error:
                    self._record(paid_key, started, error)
                    last_error = error
                else:
                    self._record(paid_key, started)
                    return RoutedReply(reply, paid_label)

        candidates = sorted((n for n in pool if n != early), key=lambda n: n != self.preferred_flash.get(kind))
        ready = [n for n in candidates if self.cooldown.get((n, kind), 0) <= time.monotonic()]
        flash_limit = 1 if (structured or is_passive) else 2
        flash_timeout = 4 if structured else (5 if is_passive else 7)
        for name in ready[:flash_limit]:
            try:
                reply = await self._free(name, contents, opts, flash_timeout, check, kind)
            except Exception as error:
                last_error = error
                continue
            self.preferred_flash[kind] = name
            return RoutedReply(reply, name)

        if not prompt:
            if last_error is not None:
                raise last_error
            raise ValueError('No suitable multimodal or long-context model available')
        system = options.get('system_instruction') or ''
        if not isinstance(system, str):
            raise ValueError('Unsupported system instruction')
        request = system + ('\nReturn JSON only.' if structured else '') + '\n' + prompt
        started = time.monotonic()
        try:
            mimo_timeout = 6 if structured else (8 if is_passive else 15)
            answer = await asyncio.wait_for(
                self.bot.call_mimo_direct_question(request, 'mimo-v2.6-flash'), mimo_timeout)
            result = check(SimpleNamespace(text=answer, candidates=[], provider='mimo'))
        except Exception as error:
            self._record(('mimo', kind), started, error)
            raise
        self._record(('mimo', kind), started)
        return result
