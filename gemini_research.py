"""Free-first scoped Gemini planning and direct Argon calls; retain catalog helpers."""
import asyncio
import re
import time

from paid_gemini import PAID_MODELS
from model_catalogs import flash_candidates

RESEARCH_MODE = 'gemini-research'
DIRECT_ARGON_MODE = 'gemini-argon-direct'
MODEL_TIMEOUT = 600
PLANNING_FREE_TIMEOUT = 20
EXCLUDE = ('image', 'audio', 'tts', 'transcribe', 'live', 'embedding', 'robotics',
           'omni', 'customtools', 'deep-research', 'antigravity')


def is_research_model(name):
    value = str(name).removeprefix('models/').lower()
    return (value.startswith('gemini-') and bool(re.search(r'-(?:pro|argon|carbon|neon)(?:-|$)', value))
            and not any(word in value for word in EXCLUDE))


def research_model_score(name):
    value = name.lower()
    version = re.search(r'^gemini-(\d+)(?:\.(\d+))?(?:-|$)', value)
    major, minor = (int(version[1]), int(version[2] or 0)) if version else (0, 0)
    return major, minor, 'neon' in value, 'argon' in value, 'carbon' in value, 'preview' not in value, value.endswith('-latest'), value


def rank_research_models(names):
    names = {str(name).removeprefix('models/') for name in names if is_research_model(name)}
    return sorted(names, key=research_model_score, reverse=True)


def research_model_queue(bot):
    names = list(getattr(bot, 'AVAILABLE_RESEARCH_MODELS', []))
    if not names:
        names = list(getattr(bot, 'AVAILABLE_ORGANIZER_MODELS', [])) + list(getattr(bot, 'AVAILABLE_CHAT_MODELS', []))
    return rank_research_models(names)


def failure_code(error):
    if isinstance(error, (asyncio.TimeoutError, TimeoutError)):
        return 'timeout'
    code = getattr(error, 'code', None)
    return str(code) if isinstance(code, int) else type(error).__name__


async def generate_research(bot, prompt, max_tokens=8192, *, purpose='neon-answer', validator=None, json_mode=False):
    if purpose not in ('research-plan', 'neon-answer', 'argon-answer', 'carbon-answer'):
        raise ValueError('Unsupported Gemini fallback purpose')
    paid_models = PAID_MODELS[purpose]
    free_models = ('gemini-4-neon',)
    timeout = PLANNING_FREE_TIMEOUT if purpose == 'research-plan' else MODEL_TIMEOUT
    reserve = flash_candidates(getattr(bot, 'FREE_FLASH_MODELS', ()))
    tiers = (('free', free_models), ('paid', paid_models), ('flash', reserve))
    config = {'temperature': 0.1 if json_mode else 0.3, 'max_output_tokens': max_tokens, 'tools': [],
              'http_options': {'timeout': timeout * 1000, 'retry_options': {'attempts': 1}}}
    if json_mode:
        config['response_mime_type'] = 'application/json'
    failures = []
    if not hasattr(bot, '_scoped_gemini_cooldowns'):
        bot._scoped_gemini_cooldowns = {}
    cooldowns = bot._scoped_gemini_cooldowns
    for tier, models in tiers:
        if tier == 'paid' and not getattr(bot, 'RESEARCH_PAID_ENABLED', False):
            continue
        if tier == 'flash':
            models = [m for m in models if cooldowns.get((tier, m), 0) <= time.monotonic()][:2]
        for model in models:
            if cooldowns.get((tier, model), 0) > time.monotonic():
                failures.append(tier + '/' + model + ':quota-cooldown')
                continue
            print('[Scoped Gemini]: Trying', tier, purpose, model)
            try:
                if tier != 'paid':
                    deadline = 5 if tier == 'flash' else timeout
                    response = await asyncio.wait_for(getattr(bot.client, 'raw', bot.client).aio.models.generate_content(
                        model=model, contents=prompt, config=bot.gemini_content_config(**config)), timeout=deadline)
                else:
                    from paid_gemini import PaidBudgetExhausted, generate_paid
                    response = await generate_paid(bot, model, prompt, config, purpose)
                text = (response.text or '').strip()
                if not text:
                    raise ValueError('Empty Gemini answer')
                result = validator(text) if validator else text
                print('[Scoped Gemini]: Succeeded', tier, model)
                return result
            except Exception as error:
                code = failure_code(error)
                if tier == 'paid' and type(error).__name__ == 'PaidBudgetExhausted':
                    failures.append(tier + '/' + model + ':budget-exhausted')
                    break
                if code in ('503', 'timeout'):
                    cooldowns[(tier, model)] = time.monotonic() + 10
                if code == '429':
                    retry = (getattr(error, 'headers', None) or {}).get('Retry-After', '')
                    delay = min(3600, max(1, int(retry))) if str(retry).isdigit() else 60
                    cooldowns[(tier, model)] = time.monotonic() + delay
                failures.append(tier + '/' + model + ':' + code)
                print('[Scoped Gemini unavailable]:', tier, model, code)
    if purpose != 'research-plan':
        text = await bot.call_mimo_direct_question(prompt, 'mimo-v2.6-flash')
        return validator(text) if validator else text
    raise RuntimeError('Gemini research candidates unavailable: ' + ', '.join(failures))
