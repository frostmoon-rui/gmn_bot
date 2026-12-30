"""Readable weather hierarchy: unified timeline, auto-scaled axes and compact multi-column cards."""
from datetime import date, timedelta
from io import BytesIO
import math
import re

from corner_geometry import WEATHER_PANEL_RADIUS

from PIL import Image, ImageDraw
from weather_report import METRICS, local_time
from weather_standard import number, row_time, sample_time
from weather_status import LABELS as STATUS_LABELS, footer_lines

WIDTH, MARGIN, GAP = 1800, 48, 20
INK, MUTED, PAPER = '#203348', '#607486', '#eff3f7'
CARD_BORDER = '#d6e1ea'
PAST_SHADE = '#f3f6fa'
NOW_LINE = '#2b7a8c'
NOW_PILL_BG = '#e2f1f4'
NOW_PILL_BORDER = '#8fc1cc'
AXIS_UNITS = {'uv': 'UV'}
COLORS = {
    'temp': '#d66b3d', 'feels_like': '#8260b0', 'min_temp': '#557fba', 'max_temp': '#d66b3d',
    'precipitation_mm': '#238d9e', 'rain_mm': '#568cce', 'showers_mm': '#599c83',
    'probability': '#8260b0', 'thunderstorm_probability': '#b98b30',
    'wind_kmph': '#238d9e', 'wind_gust_kmph': '#8260b0', 'wind_degrees': '#66798a',
    'humidity': '#568cce', 'cloudCover': '#8a94a2', 'pressure_hpa': '#558b81',
    'surface_pressure_hpa': '#8b78b1', 'dew_point': '#238d9e', 'heat_index': '#c97c46',
    'wind_chill': '#557fba', 'uv': '#bc8532', 'visibility_km': '#558b81', 'snowfall_cm': '#568cce',
}
RAIN = {'precipitation_mm', 'rain_mm', 'showers_mm'}
DAILY_NAMES = {
    'uv': 'uv_index_max', 'wind_kmph': 'wind_speed_10m_max',
    'wind_gust_kmph': 'wind_gusts_10m_max', 'feels_like': 'apparent_temperature_max',
    'precipitation_mm': 'precipitation_sum',
}

TEMPERATURE = {'temp', 'feels_like', 'min_temp', 'max_temp', 'dew_point', 'heat_index', 'wind_chill'}
THERMAL_AUX = ('dew_point', 'heat_index', 'wind_chill')
PRECIPITATION = {'precipitation_mm', 'rain_mm', 'showers_mm', 'probability', 'thunderstorm_probability'}
WIND = {'wind_kmph', 'wind_gust_kmph', 'wind_degrees'}


def primary_panel(keys):
    return bool(set(keys) & (TEMPERATURE | PRECIPITATION | WIND))


def panel_batches(specs):
    """Keep temperatures full width, pair rain/wind, and pack secondary charts into 2- or 3-column rows."""
    batches = []
    index = 0
    total = len(specs)
    while index < total:
        keys = set(specs[index])
        if keys & TEMPERATURE:
            batches.append(specs[index:index + 1])
            index += 1
            continue
        following = set(specs[index + 1]) if index + 1 < total else set()
        if keys & PRECIPITATION and following & WIND:
            if index + 3 == total and not primary_panel(specs[index + 2]):
                batches.append(specs[index:index + 3])
                index += 3
            else:
                batches.append(specs[index:index + 2])
                index += 2
            continue
        end = index
        while end < total and not primary_panel(specs[end]):
            end += 1
        rem = end - index
        if rem == 0:
            batches.append(specs[index:index + 1])
            index += 1
        elif rem == 3:
            batches.append(specs[index:index + 3])
            index += 3
        elif rem >= 2:
            batches.append(specs[index:index + 2])
            index += 2
        else:
            batches.append(specs[index:index + 1])
            index += 1
    return batches


def metric_unit(key):
    return '%' if key == 'probability' else METRICS[key]


def axis_groups(keys):
    """Share panels, never scales, when units differ. Wind bearings use arrows."""
    groups = {}
    for key in keys:
        if key != 'wind_degrees':
            groups.setdefault(metric_unit(key), []).append(key)
    return list(groups.items())


def _nice_step(raw, allowed=(1, 2, 2.5, 5, 10)):
    raw = max(float(raw), 1e-6)
    base = 10 ** math.floor(math.log10(raw))
    return next(k * base for k in allowed if k * base >= raw - 1e-12)


def _fixed_step(raw, allowed):
    raw = max(float(raw), 1e-6)
    return next((step for step in allowed if step >= raw - 1e-12), allowed[-1])


def _unit_step(span, unit):
    raw = max(float(span), 1e-6) / 4.0
    if unit == '%':
        return _fixed_step(raw, (5, 10, 20, 25, 50))
    if unit == '':
        return _fixed_step(raw, (0.5, 1, 2, 2.5, 5, 10))
    return _nice_step(raw, (1, 2, 2.5, 5, 10))


def scale_bounds(values, unit, zero=False):
    """Choose tight, honest axis bounds so low-variation metrics remain visually expressive."""
    values = [v for value in values if (v := number(value)) is not None]
    if not values:
        return (0.0, 20.0) if unit == '%' else (0.0, 1.0)
    lo_v, hi_v = min(values), max(values)
    span = hi_v - lo_v

    if unit == '%':
        if hi_v <= 0:
            return 0.0, 20.0
        min_span = 20.0
        if zero and lo_v <= 25.0:
            low = 0.0
            high = min(100.0, max(min_span, hi_v * 1.2 + 2.0))
        else:
            pad = max(span * 0.14, 3.0)
            low = max(0.0, lo_v - pad)
            high = min(100.0, hi_v + pad)
            if high - low < min_span:
                mid = (lo_v + hi_v) / 2.0
                low = max(0.0, mid - min_span / 2.0)
                high = min(100.0, low + min_span)
                low = max(0.0, high - min_span)
            if zero and low <= 15.0:
                low = 0.0
        step = _unit_step(high - low, '%')
        low = max(0.0, math.floor(low / step) * step)
        high = min(100.0, math.ceil(high / step) * step)
        if high <= low:
            high = min(100.0, low + step)
        return round(low, 6), round(high, 6)

    if unit in {'mm', 'cm'}:
        if hi_v <= 0:
            return (0.0, 0.4) if unit == 'mm' else (0.0, 1.0)
        if unit == 'mm' and hi_v <= 0.05:
            return 0.0, 0.12
        high = max(hi_v * 1.22, 0.1 if unit == 'mm' else 0.2)
        step = _unit_step(high, unit)
        return 0.0, round(math.ceil(high / step) * step, 6)

    if unit == '':  # UV index
        if hi_v <= 0:
            return 0.0, 2.0
        high = max(hi_v * 1.25, 1.0 if hi_v <= 0.8 else 2.0)
        step = _unit_step(high, '')
        return 0.0, round(math.ceil(high / step) * step, 6)

    if unit == 'km/h':
        if hi_v <= 0:
            return 0.0, 10.0
        if not zero or (lo_v >= 15.0 and span < hi_v * 0.45):
            pad = max(span * 0.16, 2.0)
            low = max(0.0, lo_v - pad)
            high = hi_v + pad
            if high - low < 6.0:
                mid = (lo_v + hi_v) / 2.0
                low = max(0.0, mid - 3.0)
                high = low + 6.0
        else:
            low = 0.0
            high = max(hi_v * 1.18, 4.0)
        step = _unit_step(high - low, unit)
        low = max(0.0, math.floor(low / step) * step)
        high = math.ceil(high / step) * step
        return round(low, 6), round(high, 6)

    if unit == 'km':  # Visibility: auto-range >= 4 km span, clamped >= 0
        pad = max(span * 0.16, 1.0)
        low = max(0.0, lo_v - pad)
        high = hi_v + pad
        if high - low < 4.0:
            mid = (lo_v + hi_v) / 2.0
            low = max(0.0, mid - 2.0)
            high = low + 4.0
        step = _unit_step(high - low, unit)
        if high >= 10.0 and step < 2.0:
            step = 2.0
        low = max(0.0, math.floor(low / step) * step)
        high = math.ceil(high / step) * step
        return round(low, 6), round(high, 6)

    if unit == 'hPa':
        pad = max(span * 0.16, 1.0)
        low, high = lo_v - pad, hi_v + pad
        if high - low < 4.0:
            mid = (lo_v + hi_v) / 2.0
            low, high = mid - 2.0, mid + 2.0
        step = _unit_step(high - low, unit)
        return round(math.floor(low / step) * step, 6), round(math.ceil(high / step) * step, 6)

    pad = max(span * 0.22, 1.5) if unit == '°C' else max(span * 0.16, 0.5)
    low, high = lo_v - pad, hi_v + pad
    if unit == '°C' and high - low < 4.0:
        mid = (lo_v + hi_v) / 2.0
        low, high = mid - 2.0, mid + 2.0
    if zero:
        low = 0.0
        high = max(high, 0.2)
    step = _unit_step(high - low, unit)
    return round(math.floor(low / step) * step, 6), round(math.ceil(high / step) * step, 6)


def axis_ticks(low, high, unit):
    span = high - low
    if span <= 0:
        return [round(low, 6)]
    if unit == 'mm' and abs(low) < 1e-9 and abs(high - 0.12) < 1e-9:
        return [0.0, 0.03, 0.06, 0.09, 0.12]
    step = _unit_step(span, unit)
    # Match exact divisor if span is already a clean 3..6 multiple of a smaller step
    if abs(round(span / step) * step - span) > 1e-6:
        for div in (4, 5, 3):
            cand = span / div
            if abs(round(cand, 3) - cand) < 1e-6:
                step = cand
                break
    first = math.ceil((low - 1e-9) / step) * step
    count = int(math.floor((high - first + 1e-9) / step)) + 1
    ticks = [round(first + i * step, 6) for i in range(max(1, count))]
    if ticks[0] > low + 1e-6:
        ticks.insert(0, round(low, 6))
    if ticks[-1] < high - 1e-6:
        ticks.append(round(high, 6))
    return ticks


def spaced_ticks(ticks, yy, min_gap=34):
    """Filter intermediate ticks so axis labels never collide vertically."""
    if len(ticks) <= 2:
        return ticks
    kept = [ticks[0]]
    last_y = yy(ticks[0])
    for tick in ticks[1:-1]:
        cy = yy(tick)
        if abs(last_y - cy) >= min_gap and abs(cy - yy(ticks[-1])) >= min_gap:
            kept.append(tick)
            last_y = cy
    kept.append(ticks[-1])
    return kept


def elapsed_seconds(first, second):
    if first is None or second is None or bool(first.tzinfo) != bool(second.tzinfo):
        return None
    return second.timestamp() - first.timestamp() if first.tzinfo else (second - first).total_seconds()


def connected_runs(rows, key, times, daily=False):
    """Missing or un-timed samples and real time gaps interrupt a line."""
    runs, current = [], []
    for index, row in enumerate(rows):
        if number(row.get(key)) is None:
            if current:
                runs.append(current)
            current = []
            continue
        if current:
            previous = current[-1]
            a, b = times[previous], times[index]
            gap = elapsed_seconds(a, b)
            if gap is None or not 0 < gap <= (129600 if daily else 5400):
                runs.append(current)
                current = []
        current.append(index)
    if current:
        runs.append(current)
    return runs


def daily_range(row):
    low, high = number(row.get('min_temp')), number(row.get('max_temp'))
    return (None, None) if low is not None and high is not None and low > high else (low, high)


def temperature_sample(row, keys):
    """Keep true bounds distinct from an hourly temperature/feels-like comparison."""
    if any(key in keys for key in ('min_temp', 'max_temp')):
        low, high = daily_range(row)
        marks = [(key, value) for key, value in (('min_temp', low), ('max_temp', high)) if value is not None]
        marks += [(key, row[key]) for key in ('temp', 'feels_like') if key in keys and number(row.get(key)) is not None]
        span = (low, high) if low is not None and high is not None else None
    else:
        marks = [(key, row[key]) for key in ('temp', 'feels_like') if key in keys and number(row.get(key)) is not None]
        span = (min(v for _, v in marks), max(v for _, v in marks)) if len(marks) == 2 else None
    return marks, span


def combine_hourly_timeline(data, hourly, target='today'):
    """Place available past hourly history ahead of forecast hours on one continuous timeline."""
    if target == 'tomorrow':
        return hourly, 0, len(hourly), None
    raw_history = list(data.get('history_hours', []) or [])
    if not raw_history:
        report_dt = sample_time(data.get('report_time'), data)
        if report_dt and hourly:
            valid = [t for row in hourly if (t := sample_time(row_time(row), data)) is not None]
            if len(valid) >= 2:
                g1 = elapsed_seconds(valid[0], report_dt)
                g2 = elapsed_seconds(report_dt, valid[-1])
                if g1 is not None and g2 is not None and g1 > 0 and g2 > 0:
                    return hourly, 0, len(hourly), report_dt
        return hourly, 0, len(hourly), None

    hist_timed = [(sample_time(row_time(row), data), idx, row) for idx, row in enumerate(raw_history)]
    if all(t is not None for t, _, _ in hist_timed):
        hist_timed.sort(key=lambda item: (
            item[0].timestamp() if item[0].tzinfo else (item[0].toordinal() * 86400 + item[0].hour * 3600 + item[0].minute * 60),
            item[1],
        ))
    first_forecast_t = next((t for row in hourly if (t := sample_time(row_time(row), data)) is not None), None)
    past = []
    for t, _, row in hist_timed:
        if first_forecast_t is not None and t is not None:
            gap = elapsed_seconds(t, first_forecast_t)
            if gap is not None and gap <= 0:
                continue
        past.append(row)
    past = past[-24:]
    if not past:
        return hourly, 0, len(hourly), None
    if not hourly:
        return past, len(past), 0, None

    combined = past + hourly
    report_dt = sample_time(data.get('report_time'), data)
    last_past_t = sample_time(row_time(past[-1]), data)
    first_fut_t = sample_time(row_time(hourly[0]), data)
    now_dt = None
    if report_dt is not None and last_past_t is not None and first_fut_t is not None:
        g1 = elapsed_seconds(last_past_t, report_dt)
        g2 = elapsed_seconds(report_dt, first_fut_t)
        if g1 is not None and g2 is not None and g1 >= -1800 and g2 >= -3600:
            now_dt = report_dt
    if now_dt is None:
        now_dt = first_fut_t or last_past_t
    return combined, len(past), len(hourly), now_dt


def _now_word(labels):
    if labels.get('now') and not (labels.get('now') == 'Now' and re.search(r'[\u4e00-\u9fff\u3040-\u30ff\u0400-\u04ff]', str(labels.get('title', '')))):
        return labels['now']
    sample = str(labels.get('title', '') + labels.get('hours', ''))
    if re.search(r'[\u4e00-\u9fff]', sample):
        return '现在'
    if re.search(r'[\u3040-\u30ff]', sample):
        return '現在'
    if re.search(r'[\u0400-\u04ff]', sample):
        return 'Сейчас'
    return labels.get('now') or 'Now'


def _timeline_badge(labels, past_count, future_count, now_clock=''):
    now_word = _now_word(labels)
    now_tag = f'{now_word} {now_clock}'.strip()
    sample = str(labels.get('title', '') + labels.get('hours', ''))
    if re.search(r'[\u4e00-\u9fff]', sample):
        return f'过去{past_count}h · {now_tag} · 未来{future_count}h'
    if re.search(r'[\u3040-\u30ff]', sample):
        return f'過去{past_count}h · {now_tag} · 今後{future_count}h'
    if re.search(r'[\u0400-\u04ff]', sample):
        return f'-{past_count}ч · {now_tag} · +{future_count}ч'
    return f'Past {past_count}h · {now_tag} · Next {future_count}h'


class Painter:
    def __init__(self, font, labels, translate):
        self.font, self.labels, self.translate = font, labels, translate
        self.draw = ImageDraw.Draw(Image.new('RGB', (1, 1)))

    def face(self, size, bold=False):
        try:
            return self.font(size, bold=bold)
        except TypeError:
            return self.font(size)

    def write(self, x, y, text, size=26, color=INK, width=None, bold=False):
        text = str(text).replace('[SPLIT]', ' ').replace('[CQ:', '(').replace('\n', ' ')
        face = self.face(size, bold)
        if width and self.draw.textlength(text, font=face) > width:
            while text and self.draw.textlength(text + '…', font=face) > width:
                text = text[:-1]
            text += '…'
        self.draw.text((x, y), text, font=face, fill=color)

    def reading(self, x, y, text, color, width):
        size = 82
        while size > 40 and self.draw.textlength(text, font=self.face(size, True)) > width:
            size -= 2
        self.write(x, y, text, size, color, width, bold=True)

    def wrap(self, text, width, size):
        lines, current = [], ''
        for token in re.findall(r'\S+\s*', str(text)):
            if current and self.draw.textlength((current + token).rstrip(), font=self.font(size)) > width:
                lines.append(current.rstrip())
                current = ''
            for character in token:
                if current and self.draw.textlength((current + character).rstrip(), font=self.font(size)) > width:
                    lines.append(current.rstrip())
                    current = ''
                current += character
        return lines + [current.rstrip()] if current else lines

    def label(self, key, daily=False):
        key = DAILY_NAMES.get(key, key) if daily else key
        return self.labels.get(key, key)

    def _dashed_line(self, a, b, color, width=3, dash=10, gap=6):
        dist = math.dist(a, b)
        if dist <= 0:
            return
        step = dash + gap
        pos = 0.0
        while pos < dist:
            f = pos / dist
            g = min(1.0, (pos + dash) / dist)
            self.draw.line(
                (a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f,
                 a[0] + (b[0] - a[0]) * g, a[1] + (b[1] - a[1]) * g),
                fill=color, width=width,
            )
            pos += step

    def _draw_past_shade(self, left, right, top, base, now_x):
        if now_x is None:
            return
        clamped = max(left, min(right, now_x))
        if clamped > left + 2:
            self.draw.polygon([(left, top), (clamped, top), (clamped, base), (left, base)], fill=PAST_SHADE)

    def _draw_now_line(self, left, right, top, base, now_x, now_text, compact=False, show_time=False):
        if now_x is None or not (left - 2 <= now_x <= right + 2):
            return
        cx = max(left, min(right, now_x))
        self._dashed_line((cx, top), (cx, base), NOW_LINE, width=2, dash=8, gap=6)
        if not now_text:
            return
        font_sz = 18 if compact else (21 if show_time else 19)
        pad_x = 8 if compact else 10
        tw = self.draw.textlength(now_text, font=self.face(font_sz, True))
        pw = tw + pad_x * 2
        ph = font_sz + 8
        min_px = left + (44 if not show_time else 4)
        max_px = right - pw - (44 if not show_time else 4)
        if max_px >= min_px:
            px = max(min_px, min(max_px, cx - pw / 2))
            py = top - ph - (6 if show_time else 4)
        else:
            px = max(left + 4, min(right - pw - 4, cx - pw / 2))
            py = top + 5
        self.draw.rounded_rectangle((px, py, px + pw, py + ph), radius=ph / 2, fill=NOW_PILL_BG, outline=NOW_PILL_BORDER, width=1)
        self.write(px + pad_x, py + 3, now_text, font_sz, NOW_LINE, bold=True)

    def legend(self, keys, width, daily=False, compact=False):
        if daily and any(key in keys for key in ('min_temp', 'max_temp')):
            keys = tuple(key for key in ('min_temp', 'max_temp') if key in keys) + tuple(
                key for key in keys if key not in {'min_temp', 'max_temp'}
            )
        font_size = 21 if compact else 25
        swatch_gap = 42 if compact else 52
        item_gap = 16 if compact else 22
        rows, current, used = [], [], 0
        for key in keys:
            unit = metric_unit(key)
            caption = self.label(key, daily) + ((' · ' + unit) if unit else '')
            length = min(width, self.draw.textlength(caption, font=self.font(font_size)) + swatch_gap)
            if current and used + length > width:
                rows.append(current)
                current, used = [], 0
            current.append((key, caption, used, length))
            used += length + item_gap
        if current:
            rows.append(current)
        return rows

    def panel_height(self, keys, width, daily, rows, major):
        compact = width < 680
        pad_x = 20 if compact else 28
        row_h = 30 if compact else 36
        legend = len(self.legend(keys, width - pad_x * 2, daily, compact)) * row_h
        if any(key in keys for key in ('temp', 'feels_like', 'min_temp', 'max_temp')):
            return (340 if daily and len(rows) <= 3 else 465 if daily else 465 if major else 420) + legend
        bearing_band = (36 if compact else 42) if 'wind_degrees' in keys and len(keys) > 1 else 0
        base_h = 295 if compact else (345 if major else 305)
        return base_h + legend + bearing_band

    def panel(self, box, keys, rows, originals, data, kind, major, now_dt=None):
        x, y, right, bottom = box
        width, daily = right - x, kind == 'daily'
        compact = width < 680
        pad_x = 20 if compact else 28
        self.draw.rounded_rectangle(box, radius=WEATHER_PANEL_RADIUS, fill='white', outline=CARD_BORDER, width=1)
        heading = self.label(keys[0], daily)
        if daily and any(key in keys for key in ('min_temp', 'max_temp')):
            heading = self.labels['min_temp'] + ' / ' + self.labels['max_temp']
        title_size = 26 if compact else (32 if major else 29)
        title_width = width - pad_x * 2
        if not (daily and any(key in keys for key in ('min_temp', 'max_temp'))):
            peak_key = next(
                (key for key in ('wind_gust_kmph', 'precipitation_mm', 'temp', 'probability', 'pressure_hpa', 'humidity', 'uv') if key in keys),
                keys[0],
            )
            peak_values = [row[peak_key] for row in rows if row.get(peak_key) is not None]
            if peak_values:
                unit_str = metric_unit(peak_key)
                if peak_key in {'pressure_hpa', 'humidity', 'visibility_km', 'temp'}:
                    lo_p, hi_p = min(peak_values), max(peak_values)
                    sep = ' ~ ' if (lo_p < 0 or hi_p < 0) else '–'
                    badge = f'{lo_p:g}{sep}{hi_p:g}{unit_str}' if hi_p != lo_p else f'{hi_p:g}{unit_str}'
                else:
                    badge_prefix = '' if compact else (self.label(peak_key, daily) + ' ')
                    badge = f'{badge_prefix}↑ {max(peak_values):g}{unit_str}'
                badge_sz = 20 if compact else 23
                badge_width = self.draw.textlength(badge, font=self.face(badge_sz, True)) + (22 if compact else 30)
                head_w = self.draw.textlength(heading, font=self.face(title_size, True))
                if badge_width + head_w + pad_x * 2 + 20 < width:
                    start = right - badge_width - pad_x
                    pill_h = 34 if compact else 40
                    self.draw.rounded_rectangle((start, y + 14, right - pad_x, y + 14 + pill_h), radius=pill_h / 2, fill='#f0f4f7')
                    self.write(start + (11 if compact else 15), y + (19 if compact else 20), badge, badge_sz, COLORS.get(peak_key, MUTED), bold=True)
                    title_width = start - x - pad_x - 12
        self.write(x + pad_x, y + 16, heading, title_size, width=title_width, bold=True)
        legends = self.legend(keys, width - pad_x * 2, daily, compact)
        leg_sz = 21 if compact else 25
        leg_row_h = 30 if compact else 36
        leg_top = y + (54 if compact else 62)
        for row_index, line in enumerate(legends):
            for key, caption, offset, length in line:
                xx, yy = x + pad_x + offset, leg_top + row_index * leg_row_h
                color = COLORS.get(key, '#66798a')
                sw = 14 if compact else 18
                if key in THERMAL_AUX and any(k in keys for k in ('temp', 'feels_like', 'min_temp', 'max_temp')):
                    self._dashed_line((xx, yy + leg_sz * 0.55), (xx + sw, yy + leg_sz * 0.55), color, width=3, dash=5, gap=3)
                else:
                    self.draw.rounded_rectangle((xx, yy + leg_sz * 0.42, xx + sw, yy + leg_sz * 0.42 + 6), radius=3, fill=color)
                self.write(xx + sw + 8, yy, caption, leg_sz, color, max(20, length - sw - 8))
        plot_top = leg_top + len(legends) * leg_row_h + (36 if compact else 42)
        if any(key in keys for key in ('temp', 'feels_like', 'min_temp', 'max_temp')):
            self.ranges(box, plot_top, keys, rows, originals, data, daily, now_dt=now_dt)
        else:
            self.trends(box, plot_top, keys, rows, originals, data, daily, now_dt=now_dt)

    def _compute_now_x(self, times, elapsed, start, stop, left, end, padding, now_dt):
        if now_dt is None or not times or stop <= start:
            return None
        first = next((stamp for stamp in times if stamp is not None), None)
        if first is None:
            return None
        delta = elapsed_seconds(first, now_dt)
        if delta is None or not (start <= delta <= stop):
            return None
        return left + padding + (end - left - 2 * padding) * (delta - start) / (stop - start)

    def ranges(self, box, top, keys, rows, originals, data, daily, now_dt=None):
        from weather_graphics import weather_icon
        x, _, right, bottom = box
        samples = [temperature_sample(row, keys) for row in rows]
        values = [value for marks, _ in samples for _, value in marks]
        aux_keys = [key for key in THERMAL_AUX if key in keys]
        for aux in aux_keys:
            values.extend(v for row in rows if (v := number(row.get(aux))) is not None)
        if not values:
            self.write(x + 28, top, self.labels['data_unavailable'], color=MUTED)
            return
        low, high = scale_bounds(values, '°C')
        band_top = top - 16
        top += 70 if daily and len(rows) <= 3 else 104
        left, end, base = x + 98, right - 54, bottom - 76

        def yy(value):
            return base - (value - low) / (high - low) * (base - top)

        times = [sample_time(row.get('date') or row_time(row), data) for row in originals]
        first = next((stamp for stamp in times if stamp is not None), None)
        elapsed = [elapsed_seconds(first, stamp) for stamp in times]
        elapsed = [value if value is not None else index * (86400 if daily else 3600)
                   for index, value in enumerate(elapsed)]
        start, stop = min(elapsed), max(elapsed)
        padding = min(84, (end - left) / max(2, len(rows)) * 0.42)
        positions = [left + padding + (end - left - 2 * padding) * (value - start) / (stop - start)
                     if stop > start else (left + end) / 2 for value in elapsed]

        now_x = None if daily else self._compute_now_x(times, elapsed, start, stop, left, end, padding, now_dt)
        self._draw_past_shade(left, end, top, base, now_x)

        ticks = spaced_ticks(axis_ticks(low, high, '°C'), yy, min_gap=36)
        for tick in ticks:
            height = yy(tick)
            self.draw.line((left, height, end, height), fill='#e5ecf1', width=1)
            self.write(x + 16, height - 16, f'{tick:g}', 26, MUTED, 78)
        self.write(left, top - 34, '°C', 24, MUTED)

        gaps = [b - a for a, b in zip(positions, positions[1:]) if b > a]
        bar_width = min(26 if daily else 16, (min(gaps) if gaps else 40) * 0.48)
        count = min(len(rows), len(rows) if daily else (7 if end - left > 1000 else 4))
        candidates = sorted({round(i * (len(rows) - 1) / max(1, count - 1)) for i in range(count)})
        multiday = not daily and len({value.date() for value in times if value}) > 1
        labelled = {}
        prev_right = None
        header_sz = 26 if (not daily and len(rows) > 36) else 30
        for index in candidates:
            original = originals[index]
            stamp = local_time(original.get('date') or row_time(original), data.get('timezone'))
            caption = stamp[5:10] if daily else (stamp[5:16].replace('T', ' ') if multiday else stamp[11:16])
            xx = positions[index]
            text_width = self.draw.textlength(caption or '—', font=self.face(header_sz, True))
            tx = max(left - 12, min(end - text_width + 12, xx - text_width / 2))
            if prev_right is None or tx >= prev_right + 22:
                labelled[index] = (original, caption, xx, tx, text_width)
                prev_right = tx + text_width
        for original, caption, xx, tx, text_width in labelled.values():
            self.write(tx, band_top, caption or '—', header_sz, INK, 220, bold=True)
            size = 34 if daily and len(rows) <= 3 else 44
            weather_icon(self.draw, xx - size / 2, band_top + 34, size, original, daily)
            self.draw.line((xx, top - 4, xx, base + 4), fill='#e9eef3', width=1)

        if now_x is not None:
            now_clock = local_time(now_dt.isoformat(), data.get('timezone'))[11:16] if now_dt else ''
            now_label = f'{_now_word(self.labels)} {now_clock}'.strip()
            self._draw_now_line(left, end, top, base, now_x, now_label, compact=False, show_time=True)

        # Draw merged thermal auxiliary series (e.g. dew point) behind primary temperature curve
        for aux in aux_keys:
            color = COLORS.get(aux, '#238d9e')
            for run in connected_runs(rows, aux, times, daily):
                pts = [(positions[index], yy(rows[index][aux])) for index in run]
                if len(pts) > 1:
                    for p1, p2 in zip(pts, pts[1:]):
                        self._dashed_line(p1, p2, color, width=3, dash=9, gap=6)
                elif len(pts) == 1:
                    xx, hh = pts[0]
                    self.draw.ellipse((xx - 3, hh - 3, xx + 3, hh + 3), fill=color)

        has_bounds = any(key in keys for key in ('min_temp', 'max_temp'))
        if not daily and not has_bounds:
            for key, line_w in (('feels_like', 3), ('temp', 4)):
                if key not in keys:
                    continue
                color = COLORS[key]
                for run in connected_runs(rows, key, times, daily=False):
                    pts = [(positions[index], yy(rows[index][key])) for index in run]
                    if len(pts) > 1:
                        self.draw.line(pts, fill=color, width=line_w)

        dense_hourly = not daily and len(rows) > 24
        endpoint_sz = 30 if (not daily and len(rows) > 36) else 34
        for index, ((marks, span), xx) in enumerate(zip(samples, positions)):
            if not marks:
                if not dense_hourly or index in labelled:
                    self.write(xx - 10, (top + base) / 2, '—', 25, MUTED)
                continue
            if span is not None:
                upper, lower = yy(span[1]), yy(span[0])
                self.draw.rounded_rectangle(
                    (xx - bar_width / 2, upper, xx + bar_width / 2, max(upper + 5, lower)),
                    radius=bar_width / 2, fill='#e4c1a8' if has_bounds else '#ddd4e7',
                )
            if not dense_hourly or index in labelled:
                for key, value in marks:
                    height = yy(value)
                    offset = 6 if (key == 'feels_like' and not dense_hourly) else 0
                    if key == 'feels_like':
                        self.draw.polygon(
                            [(xx + offset, height - 6), (xx + offset + 5, height),
                             (xx + offset, height + 6), (xx + offset - 5, height)],
                            fill=COLORS[key],
                        )
                    else:
                        self.draw.ellipse((xx - 5, height - 5, xx + 5, height + 5), fill=COLORS[key])
            if index not in labelled:
                continue
            endpoints = [mark for mark in marks if mark[0] in {'min_temp', 'max_temp'}] if has_bounds else marks
            endpoints = sorted(endpoints, key=lambda mark: mark[1])
            if len(endpoints) == 2:
                (lo_k, lo_v), (hi_k, hi_v) = endpoints
                hi_y = max(top - 30, yy(hi_v) - endpoint_sz - 10)
                lo_y = min(bottom - 72, yy(lo_v) + 10)
                min_sep = endpoint_sz + 4
                if lo_y < hi_y + min_sep:
                    shift = (hi_y + min_sep - lo_y) / 2
                    hi_y = max(top - 32, hi_y - shift)
                    lo_y = min(bottom - 68, hi_y + min_sep)
                placements = [(hi_k, hi_v, hi_y), (lo_k, lo_v, lo_y)]
            else:
                placements = [
                    (key, value, min(bottom - 72, yy(value) + 10) if key == 'min_temp' else max(top - 30, yy(value) - endpoint_sz - 10))
                    for key, value in endpoints
                ]
            for key, value, ly in placements:
                caption = f'{value:g}°C'
                tw = self.draw.textlength(caption, font=self.face(endpoint_sz, True))
                tx = max(left - 12, min(end - tw + 12, xx - tw / 2))
                self.write(tx, ly, caption, endpoint_sz, COLORS[key], bold=True)

        for index in labelled:
            wind = rows[index].get('wind_kmph')
            if wind is not None:
                caption = f'{wind:g} km/h'
                text_width = self.draw.textlength(caption, font=self.font(25))
                tx = max(left - 10, min(end - text_width + 10, positions[index] - text_width / 2))
                self.write(tx, bottom - 36, caption, 25, MUTED, 190)

    def trends(self, box, top, keys, rows, originals, data, daily, now_dt=None):
        x, _, right, bottom = box
        width = right - x
        compact = width < 680
        groups = axis_groups(keys)
        if not groups:
            groups = [('°', ['wind_degrees'])]
        if len(groups) > 2:
            raise ValueError('A weather panel supports at most two labelled unit axes')
        bearing_band = (36 if compact else 42) if 'wind_degrees' in keys and len(keys) > 1 else 0
        left_pad = 74 if compact else 98
        right_pad = (74 if compact else 98) if len(groups) > 1 else (26 if compact else 38)
        bottom_pad = (64 if daily else 86) if compact else (74 if daily else 102)
        left, end, base = x + left_pad, right - right_pad, bottom - bottom_pad - bearing_band

        times = [sample_time(row.get('date') or row_time(row), data) for row in originals]
        valid = [stamp for stamp in times if stamp is not None]
        first = valid[0] if valid else None
        elapsed = []
        for index, stamp in enumerate(times):
            delta = elapsed_seconds(first, stamp)
            elapsed.append(delta if delta is not None else index * (86400 if daily else 3600))
        low_time, high_time = min(elapsed), max(elapsed)
        span = high_time - low_time
        positions = [left + (end - left) * (v - low_time) / span if span else (left + end) / 2 for v in elapsed]
        steps = [positions[i] - positions[i - 1] for i in range(1, len(rows)) if positions[i] > positions[i - 1]]
        bar_width = max(4.0, min(28.0 if not compact else 20.0, (min(steps) if steps else 26.0) * 0.7))

        now_x = None if daily else self._compute_now_x(times, elapsed, low_time, high_time, left, end, 0.0, now_dt)
        self._draw_past_shade(left, end, top, base, now_x)

        axis_sz = 22 if compact else 26
        unit_sz = 20 if compact else 24
        dense_series = len(rows) > 24
        for axis_index, (unit, members) in enumerate(groups):
            values = [row.get(key) for row in rows for key in members if row.get(key) is not None]
            is_zero = (
                unit in {'mm', 'cm', ''}
                or unit == 'km/h'
                or (unit == '%' and any(k in {'probability', 'thunderstorm_probability'} for k in members))
            )
            low, high = scale_bounds(values, unit, zero=is_zero)

            def yy(value, low=low, high=high):
                return base - (value - low) / (high - low) * (base - top)

            for tick in spaced_ticks(axis_ticks(low, high, unit), yy, min_gap=32 if compact else 36):
                height = yy(tick)
                if axis_index == 0:
                    self.draw.line((left, height, end, height), fill='#e5ecf1', width=1)
                caption = f'{tick:g}'
                tx = x + (12 if compact else 16) if axis_index == 0 else end + (10 if compact else 16)
                self.write(tx, height - axis_sz * 0.58, caption, axis_sz, MUTED, left_pad - 14)
            axis_label = unit or AXIS_UNITS.get(members[0], self.label(members[0], daily))
            unit_w = self.draw.textlength(axis_label, font=self.font(unit_sz))
            ux = left if axis_index == 0 else max(left + 40, end - unit_w)
            self.write(ux, top - (30 if compact else 34), axis_label, unit_sz, MUTED, 140)

            for key in members:
                color = COLORS.get(key, '#66798a')
                if key in RAIN or key == 'snowfall_cm':
                    bar_members = [k for k in members if k in RAIN or k == 'snowfall_cm']
                    offset = (bar_members.index(key) - (len(bar_members) - 1) / 2) * bar_width / max(1, len(bar_members))
                    half = max(1.8, bar_width / (2 * max(1, len(bar_members))))
                    for index, row in enumerate(rows):
                        value = row.get(key)
                        if value is None:
                            continue
                        xx = positions[index] + offset
                        if value == 0:
                            self.draw.line((xx - half, base, xx + half, base), fill=color, width=3)
                        else:
                            bar_top = min(base - 2, yy(value))
                            if half < 4:
                                self.draw.polygon(
                                    [(xx - half, bar_top), (xx + half, bar_top), (xx + half, base), (xx - half, base)],
                                    fill=color,
                                )
                            else:
                                self.draw.rounded_rectangle((xx - half, bar_top, xx + half, base), radius=min(6, half), fill=color)
                    continue
                if key == 'wind_degrees':
                    for index, row in enumerate(rows):
                        if row.get(key) is not None:
                            xx, height = positions[index], yy(row[key])
                            self.draw.ellipse((xx - 4, height - 4, xx + 4, height + 4), fill=color)
                    continue
                line_w = 4 if (compact or dense_series) else 5
                for run in connected_runs(rows, key, times, daily):
                    points = [(positions[index], yy(rows[index][key])) for index in run]
                    if len(points) > 1:
                        self.draw.line(points, fill=color, width=line_w)
                    if not dense_series or len(points) == 1:
                        r = 3.5 if compact else 4
                        for xx, height in points:
                            self.draw.ellipse((xx - r, height - r, xx + r, height + r), fill=color)
                    if len(rows) <= 12:
                        index = max(run, key=lambda i: rows[i][key])
                        caption = f'{rows[index][key]:g}'
                        lbl_sz = 20 if compact else 23
                        text_width = min(100, self.draw.textlength(caption, font=self.font(lbl_sz)))
                        label_x = max(left + 4, min(end - text_width - 4, positions[index] - text_width / 2))
                        self.write(label_x, max(top + 4, yy(rows[index][key]) - lbl_sz - 8), caption, lbl_sz, color, 100)

        if now_x is not None:
            self._draw_now_line(left, end, top, base, now_x, _now_word(self.labels), compact=compact, show_time=False)

        count = min(len(rows), 3 if compact else (6 if end - left > 1000 else 4))
        indices = sorted({round(i * (len(rows) - 1) / max(1, count - 1)) for i in range(count)})
        t_sz = 22 if compact else 26
        d_sz = 19 if compact else 22
        for index in indices:
            value = originals[index].get('date') or row_time(originals[index])
            stamp = local_time(value, data.get('timezone'))
            text = stamp[5:10] if daily else stamp[11:16]
            tw = self.draw.textlength(text or '—', font=self.face(t_sz, True))
            xx = max(left - 8, min(end - tw + 8, positions[index] - tw / 2))
            self.write(xx, base + (14 if compact else 18) + bearing_band, text or '—', t_sz, MUTED, 115, bold=True)
            if not daily:
                dtext = stamp[5:10] or '—'
                dw = self.draw.textlength(dtext, font=self.font(d_sz))
                dx = max(left - 8, min(end - dw + 8, positions[index] - dw / 2))
                self.write(dx, base + (42 if compact else 50) + bearing_band, dtext, d_sz, MUTED, 115)

        if bearing_band:
            deg_sz = 20 if compact else 23
            for index in indices:
                direction = rows[index].get('wind_degrees')
                if direction is None:
                    continue
                angle = math.radians(direction)
                start = max(left - 4, min(end - (78 if compact else 98), positions[index] - 34))
                xx, middle = start + 11, base + (24 if compact else 27)
                dx, dy = math.sin(angle) * 8, -math.cos(angle) * 8
                self.draw.line((xx - dx, middle - dy, xx + dx, middle + dy), fill=MUTED, width=2)
                self.draw.ellipse((xx + dx - 2, middle + dy - 2, xx + dx + 2, middle + dy + 2), fill=MUTED)
                self.write(start + 25, base + (10 if compact else 11), f'{direction:g}°', deg_sz, MUTED, 82)


def _alert_severity_style(entries):
    """Pick subtle severity-tinted palette for active weather alerts inside the card."""
    rank = 0
    for item in entries:
        sev = str(item.get('severity') or '').casefold()
        if any(tok in sev for tok in ('red', 'extreme', '红')):
            rank = max(rank, 4)
        elif any(tok in sev for tok in ('orange', 'severe', '橙')):
            rank = max(rank, 3)
        elif any(tok in sev for tok in ('yellow', 'moderate', '黄')):
            rank = max(rank, 2)
        elif any(tok in sev for tok in ('blue', 'minor', '蓝')):
            rank = max(rank, 1)
    palettes = {
        4: ('#fef2f2', '#fca5a5', '#dc2626', '#991b1b', '#7f1d1d'),
        3: ('#fff7ed', '#fdba74', '#ea580c', '#9a3412', '#7c2d12'),
        2: ('#fefce8', '#facc15', '#ca8a04', '#854d0e', '#713f12'),
        1: ('#eff6ff', '#93c5fd', '#2563eb', '#1e40af', '#1e3a8a'),
    }
    return palettes.get(rank, ('#fffbeb', '#fcd34d', '#d97706', '#92400e', '#78350f'))


def render_dashboard(data, labels, translate, font, target='today'):
    from weather_cards import series_rows, chart_specs
    labels = dict(STATUS_LABELS, **labels)
    painter = Painter(font, labels, translate)
    day = data.get('local_date', '')
    if target == 'tomorrow':
        day = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    hourly = [row for row in data.get('hours', []) if target != 'tomorrow' or
              local_time(row_time(row), data.get('timezone'))[:10] == day][:48]
    daily = [row for row in data.get('days', []) if row.get('date', day) >= day][:10]
    hero = dict(data)
    if target == 'tomorrow':
        original = next((row for row in daily if row.get('date') == day), {})
        hero = series_rows([original], True)[0]
        hero.update(
            desc=original.get('condition') or original.get('day_weather') or '',
            wind_force=original.get('wind_force'), wind_direction=original.get('day_wind'),
        )
    else:
        clean = series_rows([data])[0]
        for key in ('wind_force', 'wind_direction'):
            clean.pop(key, None)
        hero.update(clean)

    def value(key, unit=''):
        numeric = number(hero.get(key))
        return f'{numeric:g}' + unit if numeric is not None else labels['data_unavailable']

    details = []
    for key in ('min_temp', 'max_temp', 'humidity', 'uv', 'cloudCover', 'pressure_hpa', 'visibility_km'):
        if number(hero.get(key)) is not None:
            suffix = ' (' + labels['daily_uv' if target == 'tomorrow' or data.get('uv_kind') == 'daily maximum' else 'current_uv'] + ')' if key == 'uv' else ''
            details.append(labels[key] + ' ' + value(key, METRICS[key]) + suffix)
    support = [line.rstrip(' ·') for line in painter.wrap('   ·   '.join(details), WIDTH - 2 * MARGIN, 26)]
    aq = data.get('air_quality')
    if target != 'tomorrow' and isinstance(aq, dict):
        aq_details = []
        if number(aq.get('us_aqi')) is not None:
            cat = f" ({translate(str(aq['category']))})" if aq.get('category') else ''
            aq_details.append(f"AQI {int(round(aq['us_aqi']))}{cat}")
        for aq_key, aq_label in (('pm2_5', 'PM2.5'), ('pm10', 'PM10'), ('ozone', 'O3'), ('no2', 'NO2')):
            if number(aq.get(aq_key)) is not None:
                aq_details.append(f"{aq_label} {aq[aq_key]:g} µg/m³")
        if aq_details:
            support += [line.rstrip(' ·') for line in painter.wrap('   ·   '.join(aq_details), WIDTH - 2 * MARGIN, 26)]
    if data.get('capital_reference'):
        support += painter.wrap(labels['capital_reference'], WIDTH - 2 * MARGIN, 24)

    alerts = data.get('provider_alerts', {})
    active_alert_entries = []
    events = []
    seen_alert_keys = set()
    for payload in alerts.values():
        entries = payload.get('weatherAlerts', []) if isinstance(payload, dict) else payload if isinstance(payload, list) else []
        for event in entries:
            if not isinstance(event, dict):
                continue
            base_text = ' / '.join(str(event[key]) for key in ('eventType', 'severity') if event.get(key))
            if not base_text or base_text in seen_alert_keys:
                continue
            seen_alert_keys.add(base_text)
            active_alert_entries.append(event)
            stamp = local_time(event.get('startTime'), data.get('timezone')) if event.get('startTime') else ''
            time_note = (' · ' + stamp[5:16].replace('T', ' ')) if len(stamp) >= 16 else ''
            events.append(base_text + time_note)

    has_active_alerts = bool(events)
    notes = []
    for text in events or [labels['empty_alerts'] if alerts else labels['unavailable_alerts']]:
        notes += painter.wrap(translate(text), WIDTH - 2 * MARGIN - 60, 24)

    header = 336 + max(1, len(support)) * 34 + 18
    top_alert_box = None
    if has_active_alerts:
        top_alert_y = header + 2
        top_alert_h = 56 + len(notes) * 34 + 14
        top_alert_box = (MARGIN, top_alert_y, WIDTH - MARGIN, top_alert_y + top_alert_h)
        y = top_alert_y + top_alert_h + 14
    else:
        y = header
    sections = []

    combined_hours, past_count, future_count, now_dt = combine_hourly_timeline(data, hourly, target)
    section_inputs = []
    if combined_hours:
        hourly_kind = 'hours' if future_count > 0 else 'history'
        now_clock = local_time(now_dt.isoformat(), data.get('timezone'))[11:16] if now_dt else ''
        badge = _timeline_badge(labels, past_count, future_count, now_clock) if (past_count > 0 and future_count > 0) else ''
        section_inputs.append((hourly_kind, combined_hours, now_dt, badge))
    if daily:
        section_inputs.append(('daily', daily, None, ''))

    for kind, originals, sec_now, sec_badge in section_inputs:
        rows = series_rows(originals, kind == 'daily')
        specs = chart_specs(rows)
        if not specs:
            continue
        panels = []
        y += 56
        for batch in panel_batches(specs):
            cols = len(batch)
            cw = (WIDTH - 2 * MARGIN - GAP * (cols - 1)) // cols
            heights = [
                painter.panel_height(group, cw, kind == 'daily', rows, kind != 'history' and primary_panel(group))
                for group in batch
            ]
            row_h = max(heights)
            for column, group in enumerate(batch):
                xx = MARGIN + column * (cw + GAP)
                panels.append(((xx, y, xx + cw, y + row_h), group))
            y += row_h + GAP
        sections.append((kind, rows, originals, panels, sec_now, sec_badge))

    alert_top = y + 4
    footer = (y + 12) if has_active_alerts else (alert_top + 62 + len(notes) * 34 + 18)
    height = footer + 96
    if height > 30000:
        raise ValueError('Weather dashboard exceeds the safe canvas limit')

    from weather_graphics import SmoothDraw, raster_scale, weather_icon
    scale = raster_scale(WIDTH, height)
    image = Image.new('RGB', (round(WIDTH * scale), round(height * scale)), PAPER)
    painter.draw = draw = SmoothDraw(image, scale)

    title = labels['title'] + (' · ' + labels['tomorrow'] if target == 'tomorrow' else '')
    painter.write(MARGIN, 22, title, 42, width=WIDTH - 2 * MARGIN, bold=True)
    subtitle = labels['forecast_day'] + ': ' + day if target == 'tomorrow' else day
    stamp = local_time(data.get('report_time'), data.get('timezone')).replace('T', ' ')
    if target != 'tomorrow' and stamp:
        subtitle += '  ·  ' + labels['updated'] + ' ' + stamp
    if data.get('timezone'):
        subtitle += '  ·  ' + str(data['timezone'])
    painter.write(MARGIN, 76, subtitle, 23, MUTED, WIDTH - 2 * MARGIN)

    widths = [(WIDTH - 2 * MARGIN - 2 * GAP) * 0.44, (WIDTH - 2 * MARGIN - 2 * GAP) * 0.28, (WIDTH - 2 * MARGIN - 2 * GAP) * 0.28]
    xx = MARGIN
    for index, (key, unit) in enumerate([('temp', '°C'), ('precipitation_mm', 'mm'), ('wind_kmph', 'km/h')]):
        cw = widths[index]
        color = COLORS[key]
        draw.rounded_rectangle(
            (xx, 118, xx + cw, 318), radius=WEATHER_PANEL_RADIUS,
            fill='#f6e5d7' if index == 0 else 'white',
            outline='#e4c3a7' if index == 0 else CARD_BORDER, width=1,
        )
        heading = labels['max_temp'] if key == 'temp' and target == 'tomorrow' else labels['precipitation_sum'] if key == 'precipitation_mm' and target == 'tomorrow' else labels[key]
        primary = value('max_temp' if key == 'temp' and target == 'tomorrow' else key, unit)
        if key == 'wind_kmph' and number(hero.get(key)) is None and hero.get('wind_force'):
            heading, primary = labels['wind_force'], translate(str(hero['wind_force']))
        painter.write(xx + 24, 132, heading, 28, INK, cw - 48, bold=True)
        has_reading = number(hero.get('max_temp' if key == 'temp' and target == 'tomorrow' else key)) is not None
        has_reading = has_reading or (key == 'wind_kmph' and bool(hero.get('wind_force')))
        if has_reading:
            painter.reading(xx + 22, 162, primary, color, cw - 44)
        else:
            painter.write(xx + 22, 168, primary, 36, color, cw - 44, bold=True)
        if key == 'temp':
            weather_icon(draw, xx + cw - 82, 136, 52, original if target == 'tomorrow' else hero,
                         target == 'tomorrow', background='#f6e5d7')
            metric = 'min_temp' if target == 'tomorrow' else 'feels_like'
            detail = labels[metric] + ' ' + value(metric, '°C')
            if hero.get('desc'):
                detail += '  ·  ' + translate(str(hero['desc']))
        elif key == 'precipitation_mm':
            detail = labels['probability'] + ' ' + value('probability', '%')
        else:
            detail = labels['wind_gust_kmph'] + ' ' + value('wind_gust_kmph', 'km/h')
            if hero.get('wind_direction'):
                detail += '  ·  ' + translate(str(hero['wind_direction']))
        for line_index, line in enumerate(painter.wrap(detail, cw - 48, 24)[:2]):
            painter.write(xx + 24, 254 + line_index * 29, line, 24, MUTED, cw - 48)
        xx += cw + GAP

    for index, line in enumerate(support):
        painter.write(MARGIN, 334 + index * 34, line, 26, MUTED)

    if top_alert_box is not None:
        fill_c, border_c, accent_c, title_c, body_c = _alert_severity_style(active_alert_entries)
        ax0, ay0, ax1, ay1 = top_alert_box
        draw.rounded_rectangle(top_alert_box, radius=WEATHER_PANEL_RADIUS, fill=fill_c, outline=border_c, width=1)
        draw.rounded_rectangle((ax0 + 12, ay0 + 14, ax0 + 20, ay1 - 14), radius=4, fill=accent_c)
        painter.write(ax0 + 34, ay0 + 12, labels['alerts'], 27, title_c, bold=True)
        for index, line in enumerate(notes):
            painter.write(ax0 + 34, ay0 + 48 + index * 34, line, 24, body_c)

    for kind, rows, originals, panels, sec_now, sec_badge in sections:
        sec_y = panels[0][0][1] - 46
        sec_title = labels.get('hourly_timeline', labels[kind]) if (kind == 'hours' and sec_badge) else labels[kind]
        painter.write(MARGIN, sec_y, sec_title, 34, bold=True)
        if sec_badge:
            bw = draw.textlength(sec_badge, font=painter.face(22, True)) + 28
            bx = WIDTH - MARGIN - bw
            draw.rounded_rectangle((bx, sec_y + 2, WIDTH - MARGIN, sec_y + 38), radius=18, fill=NOW_PILL_BG, outline=NOW_PILL_BORDER, width=1)
            painter.write(bx + 14, sec_y + 7, sec_badge, 22, NOW_LINE, bold=True)
        for box, keys in panels:
            painter.panel(box, keys, rows, originals, data, kind, kind != 'history' and primary_panel(keys), now_dt=sec_now)

    if not has_active_alerts:
        draw.rounded_rectangle((MARGIN, alert_top, WIDTH - MARGIN, footer - 14), radius=WEATHER_PANEL_RADIUS, fill='#e7edf1')
        painter.write(MARGIN + 22, alert_top + 12, labels['alerts'], 28, bold=True)
        for index, line in enumerate(notes):
            painter.write(MARGIN + 22, alert_top + 50 + index * 34, line, 24, MUTED)
    for index, line in enumerate(footer_lines(data, labels)):
        painter.write(MARGIN, footer + 10 + index * 34, line, 23, MUTED, WIDTH - 2 * MARGIN)

    output = BytesIO()
    if scale != 1:
        image = image.resize((WIDTH, height), Image.Resampling.LANCZOS)
    image.save(output, 'PNG', optimize=True)
    return output.getvalue()
