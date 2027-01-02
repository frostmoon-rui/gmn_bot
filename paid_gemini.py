"""Isolated paid Gemini requests with a shared daily attempt limit."""
import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import math
from decimal import Decimal, ROUND_CEILING
from threading import Event
from uuid import uuid4

from local_settings import setting

PAID_DRAWING_MODEL = 'gemini-nano-banana-3'
IMAGE_COSTS = {'1K': 25, '2K': 36}
IMAGE_POINTS = IMAGE_COSTS['1K']
# Conservative effective conversion, independent of the provider spending cap.
MONTH_USD = 5
BUDGET_POINTS_PER_USD = 450
MONTH_POINTS = MONTH_USD * BUDGET_POINTS_PER_USD
BILLING_CYCLE_DAY = 13


class PaidBudgetExhausted(RuntimeError):
    """Reservation refused before a request was sent."""


class HourlyBudgetExhausted(PaidBudgetExhausted):
    """The current Beijing hour has insufficient points for this purpose."""


_PRIORITY = ("structured", "self-review", "research-plan", "neon-answer", "argon-answer", "carbon-answer")


def _units(value):
    """Round costs up to hundredths, never round a cap or reserve in favor of chat."""
    return int((Decimal(str(value)) * 100).to_integral_value(rounding=ROUND_CEILING))


def _hour_room(db, meter, cap):
    if not cap:
        return MONTH_POINTS * 100
    rows = db.execute("SELECT purpose, points FROM hourly_usage WHERE hour=?", (meter[0],)).fetchall()
    spent = sum(_units(points) for _, points in rows)
    priority = sum(_units(points) for label, points in rows if label in _PRIORITY)
    reserve = 0 if meter[1] in _PRIORITY else max(0, (cap + 9) // 10 - priority)
    return cap - spent - reserve


def _check_hour(db, limit, meter, cost, leave):
    raw = setting("GEMINI_PAID_HOURLY_POINTS", "auto")
    try:
        cap = limit * .40 if raw == "auto" else float(raw)
    except (TypeError, ValueError, OverflowError):
        raise HourlyBudgetExhausted("Invalid hourly points budget") from None
    if not 0 <= cap <= 2**53 or isinstance(raw, bool):
        raise HourlyBudgetExhausted("Invalid hourly points budget")
    if not cap:
        return 0
    units = int(Decimal(str(cap)) * 100)
    if not units or _units(cost) + _units(leave) > _hour_room(db, meter, units):
        raise HourlyBudgetExhausted("Hourly paid Gemini points budget reached")
    return units


def billing_cycle_day(default=BILLING_CYCLE_DAY):
    """Return the Shanghai calendar day (1-28) on which each billing month resets."""
    raw = setting("GEMINI_PAID_BILLING_DAY", default)
    if isinstance(raw, bool):
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return value if 1 <= value <= 28 else default


def billing_cycle_bounds(day, reset_day=None):
    """Return [start_iso, next_start_iso) bounds for the billing cycle containing `day`."""
    anchor = billing_cycle_day() if reset_day is None else reset_day
    if not (isinstance(anchor, int) and not isinstance(anchor, bool) and 1 <= anchor <= 28):
        anchor = BILLING_CYCLE_DAY
    parsed = datetime.strptime(day, "%Y-%m-%d").date()
    if parsed.day >= anchor:
        start_y, start_m = parsed.year, parsed.month
    elif parsed.month == 1:
        start_y, start_m = parsed.year - 1, 12
    else:
        start_y, start_m = parsed.year, parsed.month - 1
    if start_m == 12:
        end_y, end_m = start_y + 1, 1
    else:
        end_y, end_m = start_y, start_m + 1
    return f"{start_y:04d}-{start_m:02d}-{anchor:02d}", f"{end_y:04d}-{end_m:02d}-{anchor:02d}"


def _daily_room(db, day, limit, protect):
    def balance(key):
        row = db.execute("SELECT calls FROM daily_calls WHERE day=?", (key,)).fetchone()
        return _units(row[0]) if row else 0

    hold = max(0, _units(vision_reserve(limit)) - balance(day + "/vision")) if protect else 0
    cycle_start, cycle_end = billing_cycle_bounds(day)
    month = db.execute(
        "SELECT calls FROM daily_calls WHERE length(day)=10 AND day >= ? AND day < ?",
        (cycle_start, cycle_end),
    )
    return min(int(Decimal(str(limit)) * 100) - balance(day),
               MONTH_POINTS * 100 - sum(_units(row[0]) for row in month)) - hold


def text_points(model, inputs, outputs):
    # 600 points/USD, including a 10% margin. Thinking counts as output.
    factor = 2 if model == 'gemini-4-neon' else 1
    return max(.01, math.ceil((inputs + 5 * outputs) * 99 * factor / 1000) / 100)


def meter_key(purpose, model):
    hour = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H")
    return hour, purpose, model


def settle_text(path, day, reserved, model, usage, vision=False, meter=None, *, reservation_id=None):
    """Atomically reconcile one charge against its original day, hour and purpose."""
    inputs = getattr(usage, 'prompt_token_count', None)
    total = getattr(usage, 'total_token_count', None)
    if (type(inputs) is not int or type(total) is not int or not 0 <= inputs <= total
            or not 0 < total <= 2**31 or type(reserved) not in (float, int)
            or not .01 <= reserved <= MONTH_POINTS or (meter and meter[2] != model)):
        return
    actual = _units(text_points(model, inputs, total - inputs))
    held = _units(reserved)
    with closing(sqlite3.connect(path, timeout=5)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        # An aggregate from an older installation is not proof of an outstanding charge.
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='paid_reservations'").fetchone():
            return
        # Legacy callers have no attempt ID. Fail closed if two charges look identical.
        rows = db.execute("""SELECT rowid, daily_cap, hour_cap, protect, actual FROM paid_reservations
            WHERE attempt IS ? AND day=? AND hour=? AND purpose=? AND model=? AND vision=? AND held=?
            LIMIT 2""", (reservation_id, day, *(meter or ("", "", "")), vision, held)).fetchall()
        if len(rows) != 1 or rows[0][-1] is not None:
            return
        rowid, limit, cap, protect, _ = rows[0]
        delta = actual - held
        if delta > 0:
            # Record uncapped provider usage separately from locally admissible points.
            room = _daily_room(db, day, limit, protect)
            if meter:
                room = min(room, _hour_room(db, meter, cap))
            delta = min(delta, max(0, room))
        db.execute("UPDATE paid_reservations SET actual=?, booked=? WHERE rowid=?",
                   (actual, held + delta, rowid))
        if meter:
            changed = db.execute("""UPDATE hourly_usage SET settled=settled+1,
                       input_tokens=input_tokens+?, output_tokens=output_tokens+?,
                       points=ROUND(points+?,2) WHERE hour=? AND purpose=? AND model=?
                       AND settled<attempts AND ROUND(points*100)>=?""",
                       (inputs, total-inputs, delta / 100, *meter, held))
            if changed.rowcount != 1:
                raise sqlite3.IntegrityError("Missing hourly reservation")
        for key in (day, day + "/vision") if vision else (day,):
            changed = db.execute("UPDATE daily_calls SET calls=ROUND(calls+?,2) WHERE day=? AND ROUND(calls*100)>=?",
                                 (delta / 100, key, held))
            if changed.rowcount != 1:
                raise sqlite3.IntegrityError("Missing daily reservation")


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


def reserve_paid_call(path, limit, *, review=False, cost=1, leave=0, day=None, vision=False,
                      protect=False, meter=None, reservation_id=None, cancelled=None):
    """Count attempts before sending, even when an upstream response later fails."""
    if (not all(type(x) in (int, float) and 0 <= x <= 2**53 for x in (limit, cost, leave))
            or limit <= 0 or cost < 0.01):
        return False
    if meter:
        try:
            stamp = datetime.strptime(meter[0], "%Y-%m-%d %H")
        except (ValueError, TypeError):
            return False
        if stamp.strftime("%Y-%m-%d %H") != meter[0] or day and day != meter[0][:10]:
            return False
        day = meter[0][:10]
    day = day or datetime.now(timezone(timedelta(hours=8))).date().isoformat()
    held = _units(cost)
    cost = held / 100
    protect = protect and not vision
    with closing(sqlite3.connect(path, timeout=5)) as connection, connection:
        connection.execute('BEGIN IMMEDIATE')
        if cancelled is not None and cancelled.is_set():
            return False
        connection.execute('CREATE TABLE IF NOT EXISTS daily_calls (day TEXT PRIMARY KEY, calls INTEGER NOT NULL)')
        if held + _units(leave) > _daily_room(connection, day, limit, protect):
            return False
        # The aggregate tables remain readable by existing reports. No payload or user ID.
        connection.execute("""CREATE TABLE IF NOT EXISTS paid_reservations(
            attempt TEXT UNIQUE, day TEXT, hour TEXT, purpose TEXT, model TEXT, vision INTEGER,
            held INTEGER, daily_cap REAL, hour_cap INTEGER, protect INTEGER, actual INTEGER, booked INTEGER)""")
        # Retain receipts across midnight, but bound the lifetime of the auxiliary ledger.
        connection.execute("CREATE INDEX IF NOT EXISTS paid_reservation_day ON paid_reservations(day)")
        connection.execute("DELETE FROM paid_reservations WHERE day < date(?, '-2 days')", (day,))
        if reservation_id is not None and connection.execute(
                "SELECT 1 FROM paid_reservations WHERE attempt=?", (reservation_id,)).fetchone():
            return False
        cap = 0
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
            cap = _check_hour(connection, limit, meter, cost, leave)
            connection.execute('''INSERT INTO hourly_usage(hour,purpose,model,attempts,points)
                VALUES (?,?,?,1,?) ON CONFLICT(hour,purpose,model) DO UPDATE SET
                attempts=attempts+1, points=ROUND(points+excluded.points,2)''', (*meter, cost))
        connection.execute("""INSERT INTO paid_reservations
            (attempt,day,hour,purpose,model,vision,held,daily_cap,hour_cap,protect)
            VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (reservation_id, day, *(meter or ("", "", "")), vision, held, limit, cap, protect))
        for key in (day, day + "/vision") if vision else (day,):
            connection.execute("INSERT INTO daily_calls(day,calls) VALUES (?,?) "
                               "ON CONFLICT(day) DO UPDATE SET calls=ROUND(calls+excluded.calls,2)",
                               (key, cost))
        if cancelled is not None and cancelled.is_set():
            connection.rollback()
            return False
        return True


async def generate_paid(bot, model, prompt, config, purpose):
    from gemini_route import passive_turn
    if passive_turn.get():
        raise PaidBudgetExhausted("No paid calls on passive turns")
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
    # A cancelled to_thread waiter cannot stop a SQLite worker blocked on a writer.
    # Check the signal after obtaining the lock, before committing any debit.
    cancelled = Event()
    attempt = uuid4().hex
    try:
        accepted = await asyncio.to_thread(reserve_paid_call, usage, limit,
                                           reservation_id=attempt, cancelled=cancelled, **kwargs)
    except asyncio.CancelledError:
        cancelled.set()
        raise
    if not accepted:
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
                                    getattr(response, 'usage_metadata', None), purpose == 'vision', kwargs['meter'],
                                    reservation_id=attempt)
        except sqlite3.Error:
            print('[Paid Gemini] Settlement unavailable, retaining reservation')
    return response
