"""Official China Meteorological Administration (CMA) weather alert feed, cached nationwide."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import math
import re
import time
import urllib.request

TZ = timezone(timedelta(hours=8))
CMA_ALARM_URL = 'http://product.weather.com.cn/alarm/grepalarm_cn.php'
CMA_REFERER = 'http://www.weather.com.cn/alarm/'
CACHE_TTL = 15 * 60
BACKOFF_SECONDS = 180
MAX_BYTES = 1024 * 1024

_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

LEVEL_MAP = {
    '01': ('Blue', '蓝色预警', 1),
    '02': ('Yellow', '黄色预警', 2),
    '03': ('Orange', '橙色预警', 3),
    '04': ('Red', '红色预警', 4),
}

LEVEL_CN_TO_CODE = {
    '蓝色': '01',
    '黄色': '02',
    '橙色': '03',
    '红色': '04',
}

EVENT_TYPE_EN = {
    '台风': 'Typhoon',
    '暴雨': 'Heavy Rain',
    '暴雪': 'Blizzard',
    '寒潮': 'Cold Wave',
    '大风': 'Gale',
    '沙尘暴': 'Sandstorm',
    '高温': 'Heat Wave',
    '干旱': 'Drought',
    '雷电': 'Lightning',
    '冰雹': 'Hail',
    '霜冻': 'Frost',
    '大雾': 'Dense Fog',
    '霾': 'Haze',
    '道路结冰': 'Road Icing',
    '道路冰雪': 'Road Snow & Ice',
    '寒冷': 'Cold Weather',
    '强降温': 'Sharp Cooling',
    '低温': 'Low Temperature',
    '海上大风': 'Marine Gale',
    '森林火险': 'Forest Fire Risk',
    '草原火险': 'Grassland Fire Risk',
    '雷雨大风': 'Thunderstorm Gale',
    '强对流': 'Severe Convection',
    '地质灾害': 'Geological Hazard',
    '山洪': 'Flash Flood',
    '冰冻': 'Freezing Rain / Ice',
}

MUNICIPALITIES = ('北京', '上海', '天津', '重庆')

PROVINCE_NAMES = (
    '黑龙江', '吉林', '辽宁', '河北', '河南', '山东', '山西', '陕西', '甘肃', '青海',
    '江苏', '浙江', '安徽', '江西', '福建', '台湾', '湖北', '湖南', '广东', '海南',
    '四川', '贵州', '云南', '内蒙古', '新疆', '西藏', '广西', '宁夏', '北京', '上海',
    '天津', '重庆', '香港', '澳门',
)

PROVINCE_CODE_TO_CN = {
    'CN-HL': '黑龙江', 'CN-JL': '吉林', 'CN-LN': '辽宁', 'CN-HE': '河北', 'CN-HA': '河南',
    'CN-SD': '山东', 'CN-SX': '山西', 'CN-SN': '陕西', 'CN-GS': '甘肃', 'CN-QH': '青海',
    'CN-JS': '江苏', 'CN-ZJ': '浙江', 'CN-AH': '安徽', 'CN-JX': '江西', 'CN-FJ': '福建',
    'CN-TW': '台湾', 'CN-HB': '湖北', 'CN-HN': '湖南', 'CN-GD': '广东', 'CN-HI': '海南',
    'CN-SC': '四川', 'CN-GZ': '贵州', 'CN-YN': '云南', 'CN-NM': '内蒙古', 'CN-XJ': '新疆',
    'CN-XZ': '西藏', 'CN-GX': '广西', 'CN-NX': '宁夏', 'CN-BJ': '北京', 'CN-SH': '上海',
    'CN-TJ': '天津', 'CN-CQ': '重庆', 'CN-HK': '香港', 'CN-MO': '澳门',
}

ENGLISH_PROVINCE_TO_CN = {
    'heilongjiang': '黑龙江', 'jilin': '吉林', 'liaoning': '辽宁', 'hebei': '河北', 'henan': '河南',
    'shandong': '山东', 'shanxi': '山西', 'shaanxi': '陕西', 'gansu': '甘肃', 'qinghai': '青海',
    'jiangsu': '江苏', 'zhejiang': '浙江', 'anhui': '安徽', 'jiangxi': '江西', 'fujian': '福建',
    'taiwan': '台湾', 'hubei': '湖北', 'hunan': '湖南', 'guangdong': '广东', 'hainan': '海南',
    'sichuan': '四川', 'guizhou': '贵州', 'yunnan': '云南', 'inner mongolia': '内蒙古',
    'nei mongol': '内蒙古', 'xinjiang': '新疆', 'tibet': '西藏', 'xizang': '西藏',
    'guangxi': '广西', 'ningxia': '宁夏', 'beijing': '北京', 'shanghai': '上海',
    'tianjin': '天津', 'chongqing': '重庆', 'hong kong': '香港', 'macau': '澳门', 'macao': '澳门',
}

ENGLISH_CITY_TO_CN = {
    'harbin': '哈尔滨', 'changchun': '长春', 'shenyang': '沈阳', 'dalian': '大连',
    'shijiazhuang': '石家庄', 'taiyuan': '太原', 'zhengzhou': '郑州', 'jinan': '济南',
    'qingdao': '青岛', 'xian': '西安', "xi'an": '西安', 'lanzhou': '兰州', 'xining': '西宁',
    'nanjing': '南京', 'suzhou': '苏州', 'wuxi': '无锡', 'hangzhou': '杭州', 'ningbo': '宁波',
    'hefei': '合肥', 'fuzhou': '福州', 'xiamen': '厦门', 'nanchang': '南昌', 'wuhan': '武汉',
    'changsha': '长沙', 'guangzhou': '广州', 'shenzhen': '深圳', 'zhuhai': '珠海',
    'haikou': '海口', 'sanya': '三亚', 'chengdu': '成都', 'guiyang': '贵阳', 'kunming': '昆明',
    'nanning': '南宁', 'yinchuan': '银川', 'urumqi': '乌鲁木齐', 'hohhot': '呼和浩特',
    'lhasa': '拉萨', 'beijing': '北京', 'shanghai': '上海', 'tianjin': '天津', 'chongqing': '重庆',
    'taipei': '台北', 'hong kong': '香港', 'macau': '澳门', 'macao': '澳门',
}

_ADMIN_SUFFIX = re.compile(
    r'(?:维吾尔自治区|回族自治区|壮族自治区|自治区|特别行政区|'
    r'满族自治县|蒙古族自治县|彝族自治县|藏族自治县|回族自治县|哈萨克自治县|自治县|'
    r'蒙古自治州|藏族自治州|彝族自治州|傣族自治州|哈尼族彝族自治州|壮族苗族自治州|白族自治州|朝鲜族自治州|自治州|'
    r'地区|林区|新区|省|市|县|区|盟|旗)$'
)


def _strip_admin(token: str) -> str:
    clean = str(token or '').strip()
    if len(clean) <= 2:
        return clean
    stripped = _ADMIN_SUFFIX.sub('', clean)
    return stripped if len(stripped) >= 2 else clean


def parse_area_parts(area_text: str) -> tuple[str, str, str]:
    """Parse Chinese administrative area string into canonical (province, city, county)."""
    text = str(area_text or '').strip()
    if not text:
        return '', '', ''
    text = re.sub(r'^中国', '', text).strip()

    province = ''
    rest = text
    for name in sorted(PROVINCE_NAMES, key=len, reverse=True):
        m = re.match(
            rf'^{re.escape(name)}(?:维吾尔自治区|回族自治区|壮族自治区|自治区|特别行政区|省|市)?',
            rest,
        )
        if m:
            province = name
            rest = rest[m.end():].strip()
            break

    if province in MUNICIPALITIES:
        county = ''
        if rest:
            m_cnty = re.match(r'^([^省市区县旗]+?(?:新区|自治县|区|县|市|旗))', rest)
            county = _strip_admin(m_cnty.group(1) if m_cnty else rest)
        return province, province, county

    if not rest:
        return province, '', ''

    # Normalize child*parent or parent|child delimiters and whitespace
    if '*' in rest:
        parts = [p.strip() for p in rest.split('*') if p.strip()]
        rest = ' '.join(reversed(parts))
    elif '|' in rest:
        parts = [p.strip() for p in rest.split('|') if p.strip()]
        rest = ' '.join(parts)

    city = ''
    county = ''
    m_city = re.match(r'^([^省\s]+?(?:自治州|地区|盟|市))', rest)
    if m_city:
        city = _strip_admin(m_city.group(1))
        tail = rest[m_city.end():].strip()
        if tail:
            m_cnty = re.match(r'^([^省\s]+?(?:自治县|林区|新区|市|县|区|旗))', tail)
            county = _strip_admin(m_cnty.group(1) if m_cnty else tail)
    elif ' ' in rest:
        tokens = [t for t in rest.split() if t]
        if len(tokens) >= 2:
            city = _strip_admin(tokens[0])
            county = _strip_admin(tokens[1])
        elif tokens:
            city = _strip_admin(tokens[0])
    else:
        # Handle county-level or province-direct divisions cleanly
        m_tail = re.match(r'^([^省\s]+?(?:自治县|林区|新区|县|区|旗))', rest)
        if m_tail:
            county = _strip_admin(m_tail.group(1))
        else:
            city = _strip_admin(rest)
    return province, city, county


def _parse_issued_time(filename: str, now: datetime) -> tuple[str, float]:
    m = re.search(r'-(\d{14})-', str(filename or ''))
    if not m:
        return now.isoformat(timespec='seconds'), 0.0
    try:
        dt = datetime.strptime(m.group(1), '%Y%m%d%H%M%S').replace(tzinfo=TZ)
        age = max(0.0, (now - dt).total_seconds())
        return dt.isoformat(timespec='seconds'), age
    except ValueError:
        return now.isoformat(timespec='seconds'), 0.0


def _parse_coords(lon_raw, lat_raw) -> tuple[float | None, float | None]:
    try:
        lon, lat = float(lon_raw), float(lat_raw)
        if math.isfinite(lon) and math.isfinite(lat) and -180 <= lon <= 180 and -90 <= lat <= 90:
            return lon, lat
    except (TypeError, ValueError):
        pass
    return None, None


def parse_cma_payload(raw_text: str, *, now: datetime | None = None) -> list[dict]:
    """Parse CMA grepalarm_cn.php JS payload into structured nationwide weather alerts."""
    now = now or datetime.now(TZ)
    match = re.search(r'var\s+alarminfo\s*=\s*(\{.*\})', str(raw_text or ''), re.S)
    if not match:
        raise ValueError('CMA alarm payload missing alarminfo JSON')
    payload = json.loads(match.group(1).rstrip('; \r\n\t'))
    rows = payload.get('data') if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ValueError('CMA alarm data is not a list')

    alerts: list[dict] = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 7:
            continue
        area = str(row[0] or '').strip()
        filename = str(row[1] or '').strip()
        alert_id = str(row[4] or filename).strip()
        headline = str(row[6] or '').strip()
        if not area or not alert_id or not headline:
            continue

        province, city, county = parse_area_parts(area)
        if not province:
            continue
        scope = 'county' if county else ('city' if city and city != province or province in MUNICIPALITIES and not county else 'province')
        if province in MUNICIPALITIES and not county:
            scope = 'city'

        code_match = re.search(r'-(\d{2})(\d{2})\.html$', filename)
        level_code = code_match.group(2) if code_match else ''
        h_match = re.search(r'发布(.+?)(蓝色|黄色|橙色|红色)预警', headline)
        event_cn = h_match.group(1).strip() if h_match else ''
        if not level_code and h_match:
            level_code = LEVEL_CN_TO_CODE.get(h_match.group(2), '01')
        severity_en, severity_cn, level_rank = LEVEL_MAP.get(level_code, ('Blue', '蓝色预警', 1))
        if not event_cn:
            event_cn = '气象灾害'
        event_en = EVENT_TYPE_EN.get(event_cn, 'Weather Alert')

        issued_iso, age_seconds = _parse_issued_time(filename, now)
        lon, lat = _parse_coords(row[2], row[3])
        alerts.append({
            'id': alert_id,
            'area': area,
            'province': province,
            'city': city,
            'county': county,
            'scope': scope,
            'event_cn': event_cn,
            'event_en': event_en,
            'severity_cn': severity_cn,
            'severity_en': severity_en,
            'level_rank': level_rank,
            'issued_iso': issued_iso,
            'issued_time': issued_iso[:16].replace('T', ' '),
            'age_seconds': age_seconds,
            'headline': headline,
            'lon': lon,
            'lat': lat,
        })
    return alerts


def _user_area_parts(
    location_text: str,
    google_location: dict | None = None,
    *,
    allow_capital_reference: bool = True,
) -> tuple[str, str, str]:
    candidates = []
    if isinstance(google_location, dict):
        fields = ('effective_location', 'original', 'formatted_address') if allow_capital_reference else ('original', 'formatted_address')
        for field in fields:
            val = google_location.get(field)
            if isinstance(val, str) and val.strip():
                candidates.append(val.strip())
    if isinstance(location_text, str) and location_text.strip():
        candidates.append(location_text.strip())

    def _normalize_candidate(raw: str) -> str:
        s = raw.strip()
        if '*' in s:
            s = ' '.join(reversed([p.strip() for p in s.split('*') if p.strip()]))
        elif '|' in s:
            s = ' '.join([p.strip() for p in s.split('|') if p.strip()])
        return s

    best = ('', '', '')
    for text in candidates:
        prov, city, county = parse_area_parts(_normalize_candidate(text))
        if prov:
            if (bool(county), bool(city), bool(prov)) > (bool(best[2]), bool(best[1]), bool(best[0])):
                best = (prov, city, county)

    if not best[0] or not best[1] or (best[0] in MUNICIPALITIES and not best[2]):
        try:
            from community_maps import coarse_region
            cr = coarse_region(location_text or '', google_location)
            prov = best[0] or PROVINCE_CODE_TO_CN.get(cr.get('province', ''), '')
            if prov:
                for text in candidates:
                    norm = _normalize_candidate(text)
                    if re.search(r'[\u4e00-\u9fff]', norm):
                        p2, c2, d2 = parse_area_parts(prov + ' ' + norm if not norm.startswith(prov) else norm)
                        if p2 and (bool(d2), bool(c2), bool(p2)) > (bool(best[2]), bool(best[1]), bool(best[0])):
                            best = (p2, c2, d2)
                if not best[0]:
                    best = (prov, prov if prov in MUNICIPALITIES else '', '')
                elif prov in MUNICIPALITIES and not best[1]:
                    best = (prov, prov, best[2])
        except Exception:
            pass

    if not best[0]:
        for raw in candidates:
            low = raw.lower()
            for en_prov, cn_prov in ENGLISH_PROVINCE_TO_CN.items():
                if re.search(rf'\b{re.escape(en_prov)}\b', low):
                    best = (cn_prov, cn_prov if cn_prov in MUNICIPALITIES else '', best[2])
                    break
            if best[0]:
                break

    if not allow_capital_reference and isinstance(google_location, dict) and google_location.get('capital_reference'):
        return best[0], '', ''

    if best[0] and not best[1]:
        en_sources = list(candidates)
        if isinstance(google_location, dict) and google_location.get('locality_en'):
            en_sources.insert(0, str(google_location['locality_en']))
        for raw in en_sources:
            low = raw.lower()
            for en_name, cn_city in ENGLISH_CITY_TO_CN.items():
                if re.search(rf'\b{re.escape(en_name)}\b', low):
                    best = (best[0], cn_city, best[2])
                    break
            if best[1]:
                break
    return best


def match_china_alerts(
    alerts: list[dict],
    location_text: str,
    google_location: dict | None = None,
    *,
    min_level: int = 1,
    include_city_subdistricts: bool = False,
    allow_capital_reference: bool = True,
) -> list[dict]:
    """Match nationwide CMA alerts strictly to a user's bound province/city/county."""
    if isinstance(google_location, dict):
        cc = str(google_location.get('country_code') or '').upper()
        if cc and cc != 'CN':
            return []
    user_prov, user_city, user_county = _user_area_parts(
        location_text, google_location, allow_capital_reference=allow_capital_reference
    )
    if not user_prov:
        return []

    matched = []
    for alert in alerts:
        if alert.get('level_rank', 0) < min_level:
            continue
        if alert.get('province') != user_prov:
            continue
        scope = alert.get('scope')
        if scope == 'province':
            matched.append(alert)
        elif scope == 'city':
            if user_city and alert.get('city') == user_city:
                matched.append(alert)
        elif scope == 'county':
            if user_county and alert.get('county') == user_county and (not user_city or alert.get('city') == user_city):
                matched.append(alert)
            elif include_city_subdistricts and not user_county and user_city and alert.get('city') == user_city:
                matched.append(alert)

    # Sort descending by level_rank then descending by issued_iso
    matched.sort(key=lambda item: item.get('issued_iso', ''), reverse=True)
    matched.sort(key=lambda item: item.get('level_rank', 0), reverse=True)
    return matched


def as_provider_payload(matched: list[dict], *, localized_zh: bool = False, now: datetime | None = None) -> dict:
    """Convert matched CMA alerts into merge_weather's privacy-safe alerts_only structure."""
    now = now or datetime.now(TZ)
    deduped = []
    seen = set()
    for alert in matched:
        ev = alert['event_cn'] if localized_zh else alert['event_en']
        sev = alert['severity_cn'] if localized_zh else alert['severity_en']
        key = (ev, sev)
        if key in seen:
            continue
        seen.add(key)
        deduped.append({
            'alertId': alert['id'],
            'eventType': ev,
            'severity': sev,
            'startTime': alert['issued_iso'],
        })
        if len(deduped) >= 8:
            break
    return {
        'source': '中国气象局预警' if localized_zh else 'CMA Weather Alerts',
        'local_date': None,
        'alerts_only': True,
        'alerts': {'weatherAlerts': deduped},
        'fetched_at': now.isoformat(timespec='seconds'),
        'data_kind': '中国气象局官方预警源' if localized_zh else 'Official CMA weather alert feed',
    }


class ChinaWeatherAlerts:
    """Cached nationwide CMA weather alert client (one fetch per 15 minutes)."""

    def __init__(self, fetch=None):
        self.fetch = fetch or self._fetch_raw
        self._lock = asyncio.Lock()
        self._cache: tuple[float, list[dict]] | None = None
        self._failed_at: float | None = None

    @staticmethod
    def _fetch_raw(url: str = CMA_ALARM_URL) -> str:
        req = urllib.request.Request(
            url,
            headers={
                'User-Agent': 'Mozilla/5.0 (compatible; GmnWeatherBot/1.0)',
                'Referer': CMA_REFERER,
                'Accept': '*/*',
            },
        )
        with _DIRECT_OPENER.open(req, timeout=10) as resp:
            raw = resp.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError('CMA alarm feed exceeds size limit')
        return raw.decode('utf-8', errors='replace')

    async def fetch_all(self) -> list[dict]:
        async with self._lock:
            now_mono = time.monotonic()
            if self._cache and now_mono - self._cache[0] < CACHE_TTL:
                alerts = self._cache[1]
            elif self._failed_at is not None and now_mono - self._failed_at < BACKOFF_SECONDS:
                alerts = self._cache[1] if self._cache else []
            else:
                try:
                    raw = await asyncio.to_thread(self.fetch, CMA_ALARM_URL)
                    alerts = parse_cma_payload(raw)
                    self._cache = (now_mono, alerts)
                    self._failed_at = None
                    print('[CMA weather alerts]:', len(alerts), 'nationwide active alerts; refresh 900s')
                except Exception as error:
                    self._failed_at = now_mono
                    print('[CMA weather alerts unavailable]:', type(error).__name__)
                    alerts = self._cache[1] if self._cache else []
        now = datetime.now(TZ)
        refreshed = []
        for item in alerts:
            try:
                issued = datetime.fromisoformat(item['issued_iso'])
                age = max(0.0, (now - issued).total_seconds())
            except ValueError:
                age = item.get('age_seconds', 0.0)
            refreshed.append(dict(item, age_seconds=age))
        return refreshed

    async def for_location(
        self,
        location_text: str,
        google_location: dict | None = None,
        *,
        localized_zh: bool = False,
    ) -> dict | None:
        all_alerts = await self.fetch_all()
        if not all_alerts and self._cache is None:
            return None
        matched = match_china_alerts(all_alerts, location_text, google_location)
        return as_provider_payload(matched, localized_zh=localized_zh)
