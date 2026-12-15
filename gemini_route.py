"""Live Gemini policy. No paid retries for metadata probes or non-text requests."""
import asyncio
import json
from types import SimpleNamespace

HYDROGEN = 'gemini-4-hydrogen'
NEON = 'gemini-4-neon'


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
        except Exception:
            prompt = text_prompt(contents)
            if not prompt or len(prompt) > 24000 or opts.get('response_modalities'):
                raise
        options = {k: opts[k] for k in ('system_instruction','temperature','max_output_tokens',
                    'response_mime_type') if opts.get(k) is not None}
        try:
            return check(await asyncio.wait_for(generate_paid(
                self.bot, HYDROGEN, prompt, options, 'text-fallback'), 2 if structured else 3))
        except Exception as error:
            print('[Hydrogen backup]', type(error).__name__)
        system = options.get('system_instruction') or ''
        if not isinstance(system, str):
            raise ValueError('Unsupported system instruction')
        request = system + ('\nReturn JSON only.' if structured else '') + '\n' + prompt
        answer = await self.bot.call_mimo_direct_question(request, 'mimo-v2.6-flash')
        return check(SimpleNamespace(text=answer, candidates=[]))
