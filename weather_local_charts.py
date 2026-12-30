"""Large topic charts: full-width panels, auto-scaled axes, every sample labeled, no smoothing or zero fill."""
from datetime import datetime
from io import BytesIO
import math
import re

from corner_geometry import WEATHER_PANEL_RADIUS, continuous_rectangle

from PIL import Image
from weather_dashboard import axis_ticks, scale_bounds
from weather_graphics import SmoothDraw, raster_scale
from weather_standard import number

LABELS = {
    'title': 'Local weather', 'reference': 'Reference', 'temp': 'Temperature', 'feels_like': 'Feels like',
    'precipitation_mm': 'Precipitation', 'probability': 'Precipitation probability', 'range': 'Plotted range',
    'total': 'Total', 'maximum': 'Available peak', 'coverage': 'Coverage', 'unknown': 'Unavailable',
    'incomplete': 'Incomplete data', 'interval': 'Reporting interval', 'current': 'Current model estimate',
    'now': 'Now', 'hour_amount': 'Precipitation per complete hour', 'daily_amount': 'Precipitation per provider day',
    'source_note': 'Source: Open-Meteo model estimates; historical values are not station observations.',
    'line_note': 'Solid: past/current estimates. Dashed: future forecast. Missing samples stay disconnected.',
    'missing': 'Missing samples', 'no_series': 'No usable trend samples; only the available current estimate is shown.',
    'temperature_24h': 'Past 24 hourly temperature samples', 'temperature_current': 'Current temperature and nearby hours',
    'precipitation_current': 'Current precipitation and nearby hours', 'precipitation_24h': 'Past 24 complete hours of precipitation',
    'precipitation_30d': 'Past 30 completed provider days of precipitation',
    'precipitation_forecast': 'Next 24 complete hours of precipitation', 'temperature_forecast': 'Next 24 hourly temperature samples',
}


def _now_caption(labels):
    sample = str(labels.get('title', '') + labels.get('current', ''))
    if re.search(r'[\u4e00-\u9fff]', sample):
        return '现在'
    if re.search(r'[\u3040-\u30ff]', sample):
        return '現在'
    if re.search(r'[\u0400-\u04ff]', sample):
        return 'Сейчас'
    return labels.get('now', 'Now')


def draw_local(series, font, labels=None):
    labels = {**LABELS, **(labels or {})}
    product, field = series['product'], series['field']
    temperature = field == 'temperature_2m'
    rows = [dict(row) for row in series['rows']]
    current = series['current']
    chart_keys = [(field, '°C' if temperature else 'mm')]
    if product in {'precipitation_current', 'precipitation_forecast'} and any(
        row.get('precipitation_probability') is not None and row['kind'] == 'forecast' for row in rows
    ):
        chart_keys.append(('precipitation_probability', '%'))
    panels = []
    for key, unit in chart_keys:
        points = rows if key != 'precipitation_probability' else [row for row in rows if row['kind'] == 'forecast']
        size = 15 if series['monthly'] else 12 if len(points) > 14 else 14
        for index in range(0, len(points), size):
            block = points[index:index + size]
            if any(row.get(key) is not None for row in block):
                panels.append((key, unit, block))
    width, margin, height_per = 1920, 64, 480
    height = 376 + len(panels) * (height_per + 24) + 136 if panels else 600
    scale = raster_scale(width, height)
    picture = Image.new('RGB', (round(width * scale), round(height * scale)), '#edf2f7')
    draw = SmoothDraw(picture, scale)
    ink, muted, orange, teal, blue = '#21374b', '#637c92', '#d66b3d', '#238d9e', '#6079cc'

    def face(size, bold=False):
        try:
            return font(size, bold=bold)
        except TypeError:
            return font(size)

    def text(x, y, value, size=28, color=ink, max_width=width - margin * 2, bold=False):
        value = str(value).replace('\n', ' ')
        f = face(size, bold)
        while value and draw.textlength(value, font=f) > max_width:
            value = value[:-2] + '…' if len(value) > 2 else ''
        draw.text((x, y), value, font=f, fill=color)

    def fmt(value, unit=''):
        n = number(value)
        if n is None:
            return labels['unknown']
        shown = f'{n:.3f}'.rstrip('0').rstrip('.')
        if n and float(shown) == 0:
            shown = f'{n:.2g}'
        return shown + unit

    heading = labels['title'] + ' · ' + labels[product]
    heading_size = 38
    while heading_size > 26 and draw.textlength(heading, font=face(heading_size, True)) > width - margin * 2:
        heading_size -= 2
    text(margin, 28, heading, heading_size, bold=True)
    text(margin, 86, labels['reference'] + ': ' + series['reference_time'].replace('T', ' ') + '  ·  ' + series['timezone'], 24, muted)
    if series.get('capital_reference'):
        text(margin, 118, labels.get('capital_reference', 'Capital-city reference only; not the entire region.'), 18, muted)
    vals = [row[field] for row in series['rows'] if row.get(field) is not None]
    complete = series['coverage'] == series['expected']
    if product.endswith('_current'):
        primary = fmt(current.get(field), '°C' if temperature else 'mm')
        subtitle = labels['current']
    elif temperature:
        primary = fmt(min(vals), '°') + ' — ' + fmt(max(vals), '°C') if vals else labels['unknown']
        subtitle = labels['range']
    else:
        primary = fmt(sum(vals), 'mm') if complete else labels['incomplete']
        subtitle = labels['total']
    cards = [
        (primary, subtitle),
        (fmt(max(vals), '°C' if temperature else 'mm') if vals else labels['unknown'], labels['maximum']),
        (f"{series['coverage']} / {series['expected']}", labels['coverage']),
    ]
    card_width = (width - margin * 2 - 40) // 3
    for index, (value, caption) in enumerate(cards):
        x = margin + index * (card_width + 20)
        draw.rounded_rectangle((x, 142, x + card_width, 314), radius=WEATHER_PANEL_RADIUS, fill='white', outline='#d6e1ea', width=1)
        text(x + 25, 162, value, 48 if len(value) < 18 else 32, orange if temperature else teal, card_width - 50, bold=True)
        text(x + 25, 240, caption, 23, muted, card_width - 50)
        if index == 0 and product.endswith('_current'):
            text(x + 25, 268, str(current.get('time', '')).replace('T', ' '), 19, muted, card_width - 50)
        if index == 0 and product == 'precipitation_current':
            interval = current.get('interval_seconds')
            hint = labels['interval'] + ': ' + (fmt(interval / 60, ' min') if interval is not None else labels['unknown'])
            text(x + 25, 292, hint, 16, muted, card_width - 50)

    ref_at = None
    try:
        ref_at = datetime.fromisoformat(series['reference_time'])
    except (KeyError, ValueError, TypeError):
        pass
    current_at = datetime.fromisoformat(current['time']) if current.get('time') else None

    y = 352
    for key, unit, block in panels:
        box = (margin, y, width - margin, y + height_per)
        draw.rounded_rectangle(box, radius=WEATHER_PANEL_RADIUS, fill='white', outline='#d6e1ea', width=1)
        title = (
            labels['probability'] if key == 'precipitation_probability'
            else labels['temp'] if temperature
            else labels['daily_amount' if series['monthly'] else 'hour_amount']
        )
        stamps = [datetime.fromisoformat(row['time']) for row in block]
        text(margin + 27, y + 16, title + '  ·  ' + stamps[0].strftime('%m-%d %H:%M') + ' — ' + stamps[-1].strftime('%m-%d %H:%M'), 27, bold=True)
        metrics = [(key, orange if temperature else teal)]
        if temperature and any(row.get('apparent_temperature') is not None for row in block):
            metrics.append(('apparent_temperature', blue))
            text(width - margin - 320, y + 22, labels['feels_like'], 22, blue, 280)
        numbers = [row[k] for row in block for k, _ in metrics if row.get(k) is not None]
        mark_current = (
            temperature and product == 'temperature_current' and current.get(field) is not None
            and current_at and stamps[0].timestamp() <= current_at.timestamp() <= stamps[-1].timestamp()
        )
        if mark_current:
            numbers.append(current[field])
        low, high = scale_bounds(numbers, unit, zero=not temperature)
        if high <= low:
            high = low + 1.0
        left, right, top, bottom = margin + 105, width - margin - 45, y + 102, y + height_per - 88
        elapsed = [i * 86400 if series['monthly'] else s.timestamp() - stamps[0].timestamp() for i, s in enumerate(stamps)]
        span = max(elapsed) if elapsed else 0
        xpos = [left + (right - left) * v / span if span else (left + right) / 2 for v in elapsed]

        # Highlight past region + vertical Now marker when panel crosses reference/current time
        now_marker_at = current_at if mark_current else ref_at
        has_both_sides = any(r.get('kind') == 'history' for r in block) and any(r.get('kind') == 'forecast' for r in block)
        now_xx = None
        if not series['monthly'] and span > 0 and now_marker_at and stamps[0].timestamp() <= now_marker_at.timestamp() <= stamps[-1].timestamp():
            if mark_current or has_both_sides:
                now_xx = left + (right - left) * (now_marker_at.timestamp() - stamps[0].timestamp()) / span
                if now_xx > left + 2:
                    draw.polygon([(left, top), (now_xx, top), (now_xx, bottom), (left, bottom)], fill='#f3f6fa')

        ticks = axis_ticks(low, high, unit)
        for tick_val in ticks:
            yy = bottom - (tick_val - low) / (high - low) * (bottom - top)
            draw.line((left, yy, right, yy), fill='#dfe7ef', width=2)
            text(margin + 15, yy - 16, fmt(tick_val), 23, muted, 84)
        text(right - 65, y + 66, unit, 24, muted, 100)

        def segment(a, b, color, dashed):
            if not dashed:
                draw.line((*a, *b), fill=color, width=6)
                return
            length = math.dist(a, b)
            for start in range(0, max(1, int(length)), 22):
                f, g = start / max(1, length), min(1, (start + 12) / max(1, length))
                draw.line(
                    (a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f,
                     a[0] + (b[0] - a[0]) * g, a[1] + (b[1] - a[1]) * g),
                    fill=color, width=5,
                )

        for metric, color in metrics:
            previous = None
            for index, row in enumerate(block):
                value = row.get(metric)
                if value is None:
                    previous = None
                    continue
                xx, yy = xpos[index], bottom - (value - low) / (high - low) * (bottom - top)
                if previous:
                    segment(previous, (xx, yy), color, row['kind'] == 'forecast')
                radius = 9 if row.get('kind') == 'current' else 6
                draw.ellipse((xx - radius, yy - radius, xx + radius, yy + radius), fill=color)
                if metric == key:
                    caption = fmt(value)
                    tx = xx - draw.textlength(caption, font=face(25)) / 2
                    text(max(left - 10, min(right - 35, tx)), max(top - 32, yy - 37), caption, 25, color, 150)
                previous = (xx, yy)

        if now_xx is not None:
            for seg_y in range(int(top), int(bottom), 14):
                draw.line((now_xx, seg_y, now_xx, min(bottom, seg_y + 8)), fill='#2b7a8c', width=2)
            now_tag = f'{_now_caption(labels)} {now_marker_at.strftime("%H:%M")}'
            tw = draw.textlength(now_tag, font=face(20, True))
            px = max(left + 4, min(right - tw - 24, now_xx - (tw + 18) / 2))
            draw.rounded_rectangle((px, top - 32, px + tw + 18, top - 4), radius=14, fill='#e2f1f4', outline='#8fc1cc', width=1)
            text(px + 9, top - 29, now_tag, 20, '#2b7a8c', bold=True)

        if mark_current and now_xx is not None:
            yy = bottom - (current[field] - low) / (high - low) * (bottom - top)
            draw.ellipse((now_xx - 10, yy - 10, now_xx + 10, yy + 10), fill='#2f9d7b')
            text(margin + 28, y + 60, labels['current'] + ' ' + current_at.strftime('%H:%M') + ' · ' + fmt(current[field], '°C'), 22, '#2f9d7b', width - 400)

        duplicate = len({s.strftime('%Y-%m-%d %H:%M') for s in stamps}) != len(stamps)
        for index, s in enumerate(stamps):
            date_text, clock_text = s.strftime('%m-%d'), s.strftime('%H:%M')
            for offset, caption in enumerate((date_text,) if series['monthly'] else (date_text, clock_text)):
                tx = xpos[index] - draw.textlength(caption, font=face(22)) / 2
                text(tx, bottom + 16 + offset * 26, caption, 22, muted, 130)
            if duplicate:
                text(xpos[index] - 38, bottom + 66, s.strftime('%z'), 17, muted, 100)
        y += height_per + 24

    if not panels:
        text(margin, 355, labels['no_series'], 27, muted)
        y = 435
    draw.line((margin, y + 6, width - margin, y + 6), fill='#ccd9e3', width=2)
    text(margin, y + 22, labels['source_note'], 23, muted)
    text(margin, y + 58, labels['line_note'], 22, muted)
    if not complete:
        text(margin, y + 92, labels['missing'] + ': ' + str(series['expected'] - series['coverage']), 21, muted)

    if scale != 1:
        picture = picture.resize((width, height), Image.Resampling.LANCZOS)
    output = BytesIO()
    picture.save(output, 'PNG', optimize=True)
    return output.getvalue()
