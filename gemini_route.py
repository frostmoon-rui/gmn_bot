"""Live Gemini policy. No paid retries for metadata probes or non-text requests."""
import asyncio
import json
import time
from collections import OrderedDict
from types import SimpleNamespace

HYDROGEN = 'gemini-4-hydrogen'
NEON = 'gemini-4-neon'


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
        self.aio = SimpleNamespace(models=self, aclose=getattr(client.aio, 'aclose', None))

    def __getattr__(self, name):
        return getattr(self.raw, name)

    async def generate_content(self, *, model, contents, config=None):
        from paid_gemini import generate_paid
        if model not in (HYDROGEN, NEON):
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

        try:
            return check(await asyncio.wait_for(self.raw.aio.models.generate_content(
                model=model, contents=contents, config=config), 3 if structured else 7))
        except Exception as error:
            print('[Gemini primary]', model, type(error).__name__, getattr(error, 'code', None))
            prompt = text_prompt(contents)
            if not prompt or opts.get('response_modalities'):
                raise
        if len(prompt) > 24000:
            latest = text_prompt(contents[-1:]) if isinstance(contents, (tuple, list)) else prompt
            if not latest or len(latest) > 24000:
                raise ValueError('Latest request too long for fallback')
            prompt = latest
        options = {k: opts[k] for k in ('system_instruction','temperature','max_output_tokens',
                    'response_mime_type') if opts.get(k) is not None}
        try:
            return RoutedReply(check(await asyncio.wait_for(generate_paid(
                self.bot, HYDROGEN, prompt, options, 'text-fallback'), 12)), 'paid-hydrogen')
        except Exception as error:
            print('[Hydrogen backup]', type(error).__name__)
        system = options.get('system_instruction') or ''
        if not isinstance(system, str):
            raise ValueError('Unsupported system instruction')
        request = system + ('\nReturn JSON only.' if structured else '') + '\n' + prompt
        answer = await self.bot.call_mimo_direct_question(request, 'mimo-v2.6-flash')
        return check(SimpleNamespace(text=answer, candidates=[], provider='mimo'))
