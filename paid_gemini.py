"""Isolated paid Gemini requests with a shared daily attempt limit."""
import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3

from local_settings import setting

PAID_DRAWING_MODEL = 'gemini-nano-banana-3'
POINT_COST = {'gemini-4-neon': 15, 'gemini-4-hydrogen': 1, PAID_DRAWING_MODEL: 5}

PAID_MODELS = {
    'drawing': (PAID_DRAWING_MODEL,),
    'drawing-prompt': ('gemini-4-hydrogen',),
    'self-review': ('gemini-4-neon',),
    'text-fallback': ('gemini-4-hydrogen',),
    'research-plan': ('gemini-4-hydrogen',),
    'neon-answer': ('gemini-4-hydrogen',),
    'argon-answer': ('gemini-4-hydrogen',),
    'carbon-answer': ('gemini-4-hydrogen',),
}


def needs_deep_review(payload):
    import json
    import re
    try:
        turns = json.loads(payload).get('turns')
        return isinstance(turns, list) and 4 <= len(turns) <= 5 and any(
            isinstance(pair, list) and len(pair) == 2 and isinstance(pair[0], str)
            and re.search(r"you (?:forgot|misunderstood|got it wrong)|that's not what i meant|you missed my point", pair[0], re.I)
            for pair in turns)
    except (ValueError, TypeError, AttributeError):
        return False


def reserve_paid_call(path, limit, *, review=False, cost=1, leave=0):
    """Count attempts before sending, even when an upstream response later fails."""
    if limit <= 0:
        return False
    day = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
    with closing(sqlite3.connect(path, timeout=5)) as connection, connection:
        connection.execute('CREATE TABLE IF NOT EXISTS daily_calls (day TEXT PRIMARY KEY, calls INTEGER NOT NULL)')
        connection.execute('BEGIN IMMEDIATE')
        row = connection.execute('SELECT calls FROM daily_calls WHERE day=?', (day,)).fetchone()
        count = row[0] if row else 0
        if cost < 0.01 or round(count + cost + leave, 2) > limit:
            return False
        if review:
            marker = day + '/self-review'
            if connection.execute('SELECT 1 FROM daily_calls WHERE day=?', (marker,)).fetchone():
                return False
            connection.execute('INSERT INTO daily_calls VALUES (?,0)', (marker,))
        connection.execute('INSERT INTO daily_calls(day,calls) VALUES (?,?) '
                           'ON CONFLICT(day) DO UPDATE SET calls=excluded.calls', (day, round(count + cost, 2)))
        return True


async def generate_paid(bot, model, prompt, config, purpose):
    if model not in PAID_MODELS.get(purpose, ()):
        raise ValueError('Paid Gemini request outside permitted scope')
    if not getattr(bot, 'RESEARCH_PAID_ENABLED', False):
        raise RuntimeError('Paid research integration disabled')
    key = setting('GEMINI_RESEARCH_PAID_API_KEY', '').strip()
    if not key:
        raise RuntimeError('Paid research key not configured')
    limit = max(0, min(20, int(setting('GEMINI_PAID_DAILY_CALL_LIMIT', 4))))
    usage = Path(__file__).with_name('paid_gemini_usage.sqlite3')
    points = int(setting('GEMINI_PAID_DAILY_POINTS', 0))
    kwargs = {'review': True} if purpose == 'self-review' else {}
    if points > 0 and limit > 0:
        limit = min(points, 1000)
        kwargs['cost'] = POINT_COST[model]
    if purpose == 'drawing-prompt':
        kwargs['leave'] = POINT_COST[PAID_DRAWING_MODEL] if points > 0 else 1
    if not await asyncio.to_thread(reserve_paid_call, usage, limit, **kwargs):
        print('[Paid Gemini]: Daily attempt allowance exhausted; no API request sent')
        raise RuntimeError('Paid Gemini daily attempt limit reached')
    client = getattr(bot, '_paid_research_client', None)
    if client is None:
        from google import genai
        client = genai.Client(api_key=key)
        bot._paid_research_client = client
    timeout = {'self-review': 4, 'drawing-prompt': 20, 'drawing': 60, 'research-plan': 45}.get(purpose, 600)
    options = dict(config, tools=[], max_output_tokens=min(config.get('max_output_tokens', 4096), 4096),
                   http_options={'timeout': timeout * 1000, 'retry_options': {'attempts': 1}})
    print('[Paid Gemini]: Reserved one daily attempt;', purpose, model)
    return await asyncio.wait_for(client.aio.models.generate_content(
        model=model, contents=prompt[:24000], config=bot.gemini_content_config(**options)), timeout=timeout)
