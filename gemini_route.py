"""Live Gemini policy. No paid retries for metadata probes or non-text requests."""
import asyncio
import json
import time
from contextvars import ContextVar
from collections import Counter, OrderedDict
from model_catalogs import FLASH_RESERVE, flash_candidates
from types import SimpleNamespace
from urllib.error import URLError

HELIUM = 'gemini-helium'
HYDROGEN = 'gemini-4-hydrogen'
NEON = 'gemini-4-neon'
CHAT_PRIMARY_ORDER = (HELIUM, HYDROGEN)


mimo_deadline = ContextVar("mimo_deadline", default=None)
_TRANSPORT_NAMES = frozenset({
    "ServerDisconnectedError", "ClientConnectorError", "ClientOSError",
    "RemoteProtocolError", "ReadError", "ConnectError", "ConnectTimeout",
    "ReadTimeout", "PoolTimeout", "ProtocolError", "ServerTimeoutError",
})


def _is_transport_error(error):
    """Classify transport failures without inspecting potentially private messages."""
    if isinstance(error, (asyncio.CancelledError, ValueError, FileNotFoundError, PermissionError)):
        return False
    for obj in (error, getattr(error, "response", None)):
        for field in ("code", "status_code", "status"):
            if str(getattr(obj, field, "")).isdigit():
                return False  # HTTP responses have a separate status policy.
    if isinstance(error, URLError):
        reason = error.reason
        return isinstance(reason, (ConnectionError, TimeoutError)) or type(reason).__name__ in _TRANSPORT_NAMES
    return isinstance(error, (ConnectionError, TimeoutError)) or type(error).__name__ in _TRANSPORT_NAMES


async def _bounded(operation, seconds):
    """Reject late successes from providers that catch timeout cancellation."""
    task = asyncio.current_task()
    before = task.cancelling()
    end = time.monotonic() + seconds
    try:
        reply = await asyncio.wait_for(operation, seconds)
    finally:
        if task.cancelling() > before:
            raise asyncio.CancelledError
    if time.monotonic() > end:
        raise TimeoutError("Route attempt deadline exceeded")
    return reply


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
        self._probing = set()
        self._recent = {}
        self._paced = {}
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
        if name == "mimo":
            return  # Last resort, never suppress.
        free = not name.startswith("paid-")
        if error is None:
            self._close(key)
            if free:
                self._recent.clear()
                self._close("free")
            return
        if str(code) == "429":
            self.quota_limited.add(key)
            base = 120
        elif (str(code).isdigit() and 500 <= int(code) < 600) or _is_transport_error(error):
            base = 45
        elif name in FLASH_RESERVE and str(code) in ("403", "404"):
            self._open(key, 600)
            return
        else:
            return
        self._open(key, base)
        if free:
            now = time.monotonic()
            self._recent = {k: t for k, t in self._recent.items() if now - t <= 60}
            self._recent[name] = now
            if len(self._recent) >= 2 or "free" in self.cooldown:
                self._open("free", base)
                self._recent.clear()

    def _open(self, key, base):
        delay = 60 if key in ("budget", "budget-chat", "budget-json") else min(600, base * 2 ** min(self.failures[key], 4))
        self.failures[key] += 1
        self.cooldown[key] = time.monotonic() + delay
        print(f"[Model circuit] scope={self._label(key)} state=open seconds={delay}")

    @staticmethod
    def _label(key):
        return "/".join(key) if isinstance(key, tuple) else key

    def _close(self, key):
        self.failures.pop(key, None)
        if self.cooldown.pop(key, None) is not None:
            print(f"[Model circuit] scope={self._label(key)} state=recovered")

    def _claim(self, key, shared, *extra):
        # No await between readiness and reservation on the routing event loop.
        gates = (key, shared, *extra)
        if any(g in self._probing or self.cooldown.get(g, 0) > time.monotonic() for g in gates):
            return None
        probes = {g for g in gates if g in self.cooldown}
        # Leave the single recovery slot for an interactive turn. Do not
        # acquire anything until all diagnostics have completed successfully.
        if probes and passive_turn.get():
            return None
        for gate in probes:
            print(f"[Model circuit] scope={self._label(gate)} state=half-open")
        self._probing.update(probes)
        return probes

    async def _free(self, name, contents, opts, seconds, check, kind):
        probes = self._claim((name, kind), "free")
        if probes is None:
            raise TimeoutError("Free endpoint cooling down")
        try:
            return await self._request_free(name, contents, opts, seconds, check, kind)
        finally:
            self._probing.difference_update(probes)

    async def _request_free(self, name, contents, opts, seconds, check, kind):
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
            reply = check(await _bounded(self.raw.aio.models.generate_content(
                model=name, contents=contents, config=config), seconds))
        except Exception as error:
            self._record(key, started, error)
            raise
        self._record(key, started)
        return reply

    async def generate_content(self, *, model, contents, config=None):
        from paid_gemini import HourlyBudgetExhausted, PaidBudgetExhausted, generate_paid, meter_key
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
        last_error = None
        is_passive = passive_turn.get()
        free_order = CHAT_PRIMARY_ORDER if model in CHAT_PRIMARY_ORDER else (model,)
        deadline = time.monotonic() + (8 if is_passive else 14 if structured else 20)
        if mimo_deadline.get() is not None:
            deadline = min(deadline, mimo_deadline.get())
        if opts.get('response_modalities'):
            seconds = min(7, deadline - time.monotonic())
            if seconds <= 0:
                raise TimeoutError("Route deadline reached")
            return await self._free(model, contents, opts, seconds, check, 'generation')
        reserve = 3 if is_passive else 4

        async def attempt(name, cap, shared="free"):
            nonlocal last_error
            seconds = min(cap, deadline - time.monotonic() - (reserve if prompt else 0))
            if seconds < 0.25:
                return None
            probes = self._claim((name, kind), shared)
            if probes is None:
                return None
            try:
                return await self._request_free(name, contents, opts, seconds, check, kind)
            except Exception as error:
                last_error = error
            finally:
                self._probing.difference_update(probes)

        fresh = "free" not in self.cooldown
        for candidate in free_order:
            reply = await attempt(candidate, 2.5 if is_passive else 4 if structured else 5)
            if reply is not None:
                return reply if candidate == model else RoutedReply(reply, candidate)

        if prompt and len(prompt) > 24000:
            latest = text_prompt(contents[-1:]) if isinstance(contents, (tuple, list)) else prompt
            prompt = latest if latest and len(latest) <= 24000 else None
        options = {k: opts[k] for k in ('system_instruction','temperature','max_output_tokens',
                    'response_mime_type') if opts.get(k) is not None}
        pool = flash_candidates(getattr(self.bot, 'FREE_FLASH_MODELS', ()))
        # Quota can be model-specific. Allow one short Lite attempt, never
        # bypass an already-open upstream gate on subsequent requests.
        quota = all((n, kind) in self.quota_limited for n in free_order)
        if fresh and (quota or not prompt) and "free" not in self._probing:
            reserve_name = next((n for n in pool if not prompt or "lite" in n), None)
            if reserve_name:
                reply = await attempt(reserve_name, 2, "reserve")
                if reply is not None:
                    return RoutedReply(reply, reserve_name)
                pool = [n for n in pool if n != reserve_name]

        paid_prompt = compact_history(contents, prompt) if not structured else prompt
        # A chat pacing refusal must not consume the structured reserve.
        gate = "budget-json" if structured else "budget-chat"
        if paid_prompt and not is_passive:
            hour = meter_key("", "")[0]
            for scope, period in ((gate, hour), ("budget", hour[:10])):
                if scope in self._paced and self._paced[scope] != period:
                    self._close(scope)
                    self._paced.pop(scope)
        paced = gate in self._paced and self.cooldown.get(gate, 0) > time.monotonic()
        if paid_prompt and not is_passive and not paced:
            for paid_model, paid_label in ((HELIUM, 'paid-helium'), (HYDROGEN, 'paid-hydrogen')):
                paid_key = paid_label, kind
                hour = meter_key("", "")[0]
                started = time.monotonic()
                seconds = min(7, deadline - started - reserve)
                if seconds < 0.25:
                    break
                probes = self._claim(paid_key, "budget", gate)
                if probes is None:
                    continue
                try:
                    reply = check(await _bounded(generate_paid(
                        self.bot, paid_model, paid_prompt, options, 'text-fallback'), seconds))
                except HourlyBudgetExhausted as error:
                    self._record(paid_key, started, error)
                    if "budget" in probes:
                        self._close("budget")
                        self._paced.pop("budget", None)
                    if hour == meter_key("", "")[0]:
                        self._paced[gate] = hour
                        self._open(gate, 60)
                    paced = True
                    break
                except PaidBudgetExhausted as error:
                    self._record(paid_key, started, error)
                    if hour[:10] == meter_key("", "")[0][:10]:
                        self._paced["budget"] = hour[:10]
                        self._open("budget", 60)
                    break
                except Exception as error:
                    for probe in probes & {"budget", gate}:
                        self._paced.pop(probe, None)
                        self._close(probe)
                    self._record(paid_key, started, error)
                    last_error = error
                else:
                    for probe in probes & {"budget", gate}:
                        self._paced.pop(probe, None)
                        self._close(probe)
                    self._record(paid_key, started)
                    return RoutedReply(reply, paid_label)

                finally:
                    self._probing.difference_update(probes)

        candidates = sorted([] if paced else pool, key=lambda n: n != self.preferred_flash.get(kind))
        ready = [n for n in candidates if self.cooldown.get((n, kind), 0) <= time.monotonic()]
        for name in ready[:1 if structured or is_passive else 2]:
            reply = await attempt(name, 2 if is_passive else 4)
            if reply is not None:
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
        for attempt_no in range(2):
            started = time.monotonic()
            timeout = min(6 if structured else 15, deadline - started)
            if timeout <= 0:
                raise TimeoutError("Route deadline reached")
            attempt_end = min(deadline, started + timeout)
            try:
                previous_deadline = mimo_deadline.set(attempt_end)
                try:
                    answer = await _bounded(
                        self.bot.call_mimo_direct_question(request, 'mimo-v2.6-flash'), timeout)
                finally:
                    mimo_deadline.reset(previous_deadline)
                if time.monotonic() > attempt_end:
                    raise TimeoutError("Late fallback response")
                result = check(SimpleNamespace(text=answer, candidates=[], provider='mimo'))
            except (Exception, asyncio.CancelledError) as error:
                self._record(('mimo', kind), started, error)
                if attempt_no or not _is_transport_error(error) or deadline - time.monotonic() < 2.25:
                    raise
                await asyncio.sleep(.25)
                if deadline - time.monotonic() < 2:
                    raise
            else:
                self._record(('mimo', kind), started)
                return result
