"""Isolated paid Gemini requests with a shared daily attempt limit."""
import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import math

from local_settings import setting

PAID_DRAWING_MODEL = 'gemini-nano-banana-3'
IMAGE_COSTS = {'1K': 25, '2K': 36}
IMAGE_POINTS = IMAGE_COSTS['1K']
# Conservative effective conversion, independent of the provider spending cap.
MONTH_USD = 5
BUDGET_POINTS_PER_USD = 450
MONTH_POINTS = MONTH_USD * BUDGET_POINTS_PER_USD


class PaidBudgetExhausted(RuntimeError):
    """Reservation refused before a request was sent."""


class HourlyBudgetExhausted(PaidBudgetExhausted):
    """The current Beijing hour has insufficient points for this purpose."""


_PRIORITY = ("structured", "self-review", "research-plan", "neon-answer", "argon-answer", "carbon-answer")


def _check_hour(db, limit, meter, cost, leave):
    # The caller holds BEGIN IMMEDIATE. Include unsettled attempts across all models.
    raw = setting("GEMINI_PAID_HOURLY_POINTS", "auto")
    try:
        cap = limit * .40 if raw == "auto" else float(raw)
    except (TypeError, ValueError):
        raise HourlyBudgetExhausted("Invalid hourly points budget") from None
    if not math.isfinite(cap) or cap < 0 or isinstance(raw, bool):
        raise HourlyBudgetExhausted("Invalid hourly points budget")
    if not cap:
        return
    rows = db.execute("SELECT purpose, points FROM hourly_usage WHERE hour=?", (meter[0],)).fetchall()
    spent = sum(points for _, points in rows)
    priority = sum(points for label, points in rows if label in _PRIORITY)
    reserve = 0 if meter[1] in _PRIORITY else max(0, cap * .10 - priority)
    if round(spent + cost + leave + reserve, 2) > cap:
        raise HourlyBudgetExhausted("Hourly paid Gemini points budget reached")


def text_points(model, inputs, outputs):
    # 600 points/USD, including a 10% margin. Thinking counts as output.
    factor = 2 if model == 'gemini-4-neon' else 1
    return max(.01, math.ceil((inputs + 5 * outputs) * 99 * factor / 1000) / 100)


def meter_key(purpose, model):
    hour = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H")
    return hour, purpose, model


def settle_text(path, day, reserved, model, usage, vision=False, meter=None):
    inputs = getattr(usage, 'prompt_token_count', None)
    total = getattr(usage, 'total_token_count', None)
    if type(inputs) is not int or type(total) is not int or not 0 <= inputs <= total or total == 0:
        return
    actual = text_points(model, inputs, total - inputs)
    with closing(sqlite3.connect(path, timeout=5)) as db, db:
        db.execute('UPDATE daily_calls SET calls=ROUND(MAX(0,calls+?),2) WHERE day=?',
                   (actual - reserved, day))
        if meter:
            db.execute("""UPDATE hourly_usage SET settled=settled+1,
                       input_tokens=input_tokens+?, output_tokens=output_tokens+?,
                       points=ROUND(points+?,2) WHERE hour=? AND purpose=? AND model=?""",
                       (inputs, total-inputs, actual-reserved, *meter))
        if vision:
            db.execute('UPDATE daily_calls SET calls=ROUND(MAX(0,calls+?),2) WHERE day=?',
                       (actual - reserved, day + "/vision"))


def vision_reserve(limit):
    return min(10, max(0, limit * .10))


PAID_MODELS = {
    'vision': ('gemini-helium', 'gemini-4-hydrogen', 'gemini-4-neon'),
    'drawing': (PAID_DRAWING_MODEL,),
    'drawing-prompt': ('gemini-helium', 'gemini-4-hydrogen'),
    'self-review': ('gemini-4-neon',),
    'text-fallback': ('gemini-helium', 'gemini-4-hydrogen'),
    'research-plan': ('gemini-helium', 'gemini-4-hydrogen'),
    'neon-answer': ('gemini-helium', 'gemini-4-hydrogen'),
    'argon-answer': ('gemini-helium', 'gemini-4-hydrogen'),
    'carbon-answer': ('gemini-helium', 'gemini-4-hydrogen'),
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


def reserve_paid_call(path, limit, *, review=False, cost=1, leave=0, day=None, vision=False, protect=False, meter=None):
    """Count attempts before sending, even when an upstream response later fails."""
    if (not all(type(x) in (int, float) and math.isfinite(x) for x in (limit, cost, leave))
            or limit <= 0 or leave < 0 or cost < 0.01):
        return False
    day = day or datetime.now(timezone(timedelta(hours=8))).date().isoformat()
    with closing(sqlite3.connect(path, timeout=5)) as connection, connection:
        connection.execute('CREATE TABLE IF NOT EXISTS daily_calls (day TEXT PRIMARY KEY, calls INTEGER NOT NULL)')
        connection.execute('BEGIN IMMEDIATE')
        row = connection.execute('SELECT calls FROM daily_calls WHERE day=?', (day,)).fetchone()
        count = row[0] if row else 0
        hourly_leave = leave
        if protect and not vision:
            used = connection.execute("SELECT calls FROM daily_calls WHERE day=?", (day + "/vision",)).fetchone()
            leave += max(0, vision_reserve(limit) - (used[0] if used else 0))
        if round(count + cost + leave, 2) > limit:
            return False
        monthly = connection.execute(
            'SELECT COALESCE(SUM(calls),0) FROM daily_calls WHERE day LIKE ? AND length(day)=10',
            (day[:7] + '-%',)).fetchone()[0]
        if round(monthly + cost + leave, 2) > MONTH_POINTS:
            return False
        if vision:
            connection.execute("INSERT INTO daily_calls(day,calls) VALUES (?,?) "
                               "ON CONFLICT(day) DO UPDATE SET calls=ROUND(calls+excluded.calls,2)",
                               (day + "/vision", cost))
        if review:
            marker = day + '/self-review'
            if connection.execute('SELECT 1 FROM daily_calls WHERE day=?', (marker,)).fetchone():
                return False
            connection.execute('INSERT INTO daily_calls VALUES (?,0)', (marker,))
        if meter:
            connection.execute('''CREATE TABLE IF NOT EXISTS hourly_usage(
                hour TEXT, purpose TEXT, model TEXT, attempts INTEGER, points REAL,
                settled INTEGER DEFAULT 0, input_tokens INTEGER DEFAULT 0, output_tokens INTEGER DEFAULT 0,
                PRIMARY KEY(hour,purpose,model))''')
            _check_hour(connection, limit, meter, cost, hourly_leave)
            connection.execute('''INSERT INTO hourly_usage(hour,purpose,model,attempts,points)
                VALUES (?,?,?,1,?) ON CONFLICT(hour,purpose,model) DO UPDATE SET
                attempts=attempts+1, points=ROUND(points+excluded.points,2)''', (*meter, cost))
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
    if purpose == 'text-fallback':
        config = dict(config, max_output_tokens=max(1024, config.get('max_output_tokens') or 1024))
    if purpose == 'drawing':
        size_key = config.get('image_config', {}).get('image_size', '1K')
        if size_key not in IMAGE_COSTS or config.get('candidate_count', 1) != 1:
            raise ValueError('Unsupported drawing size or count')
    if points > 0 and limit > 0:
        limit = min(points, 1000)
        label = purpose
        if purpose == 'text-fallback':
            label = 'structured' if config.get('response_mime_type') == 'application/json' else 'chat'
        kwargs['meter'] = meter_key(label, model)
        kwargs['day'] = kwargs['meter'][0][:10]
        if purpose == 'vision':
            if (not isinstance(prompt, list) or not 2 <= len(prompt) <= 10
                    or not isinstance(prompt[-1], str) or len(prompt[-1]) > 4200):
                raise ValueError("Expected images and one question")
            for part in prompt[:-1]:
                inline = getattr(part, "inline_data", None)
                if not getattr(inline, "data", None) or not inline.mime_type.startswith("image/"):
                    raise ValueError("Expected inline image")
            kwargs["cost"] = text_points(model, len(prompt[-1].encode()) + 2048 * (len(prompt)-1), 1024)
        elif model == PAID_DRAWING_MODEL:
            kwargs['cost'] = IMAGE_COSTS[size_key]
        else:
            size = len(prompt[:24000].encode()) + len(str(config.get('system_instruction','')).encode())
            kwargs['cost'] = text_points(model, size + 64, min(config.get('max_output_tokens', 4096), 4096))
    if purpose == 'drawing-prompt':
        kwargs['leave'] = IMAGE_POINTS if points > 0 else 1
    if purpose == "vision":
        if points <= 0:
            raise PaidBudgetExhausted("Vision requires a points budget")
        kwargs["vision"] = True
        config = dict(config, max_output_tokens=1024)
    elif points > 0:
        kwargs["protect"] = True
    timeout = {"vision": 15, 'text-fallback': 12, 'self-review': 20, 'drawing-prompt': 20, 'drawing': 60, 'research-plan': 45}.get(purpose, 600)
    options = dict(config, tools=[], max_output_tokens=min(config.get('max_output_tokens', 4096), 4096),
                   http_options={'timeout': timeout * 1000, 'retry_options': {'attempts': 1}})
    if purpose == 'drawing':
        options.pop('max_output_tokens', None)
    elif purpose in ('self-review', 'drawing-prompt', 'text-fallback'):
        options['thinking_config'] = {'thinking_level': 'LOW'}
    request_config = bot.gemini_content_config(**options)
    if not await asyncio.to_thread(reserve_paid_call, usage, limit, **kwargs):
        print('[Paid Gemini]: Daily attempt allowance exhausted; no API request sent')
        raise PaidBudgetExhausted('Paid Gemini daily attempt limit or monthly budget reached')
    client = getattr(bot, '_paid_research_client', None)
    if client is None:
        from google import genai
        client = genai.Client(api_key=key)
        bot._paid_research_client = client
    print('[Paid Gemini]: Reserved one daily attempt;', purpose, model)
    response = await asyncio.wait_for(client.aio.models.generate_content(
        model=model, contents=prompt[:24000], config=request_config), timeout=timeout)
    if points > 0 and model != PAID_DRAWING_MODEL:
        try:
            await asyncio.to_thread(settle_text, usage, kwargs['day'], kwargs['cost'], model,
                                    getattr(response, 'usage_metadata', None), purpose == 'vision', kwargs['meter'])
        except sqlite3.Error:
            print('[Paid Gemini] Settlement unavailable, retaining reservation')
    return response
