"""Free, keyless supplemental weather sources: Open-Meteo Air Quality and MET Norway."""
from datetime import datetime, timezone
import math
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MET_NO_USER_AGENT = "GmnWeatherBot/1.0 (+https://github.com/frostmoon-rui/gmn_bot)"


def _finite(value, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or not (low <= value <= high):
        return None
    return round(float(value), 2)


def aqi_category(us_aqi):
    if us_aqi is None:
        return None
    if us_aqi <= 50:
        return "Good"
    if us_aqi <= 100:
        return "Moderate"
    if us_aqi <= 150:
        return "Sensitive"
    if us_aqi <= 200:
        return "Unhealthy"
    if us_aqi <= 300:
        return "Very unhealthy"
    return "Hazardous"


def fetch_air_quality(point, request_fn):
    """Fetch current US AQI and particulate readings from Open-Meteo Air Quality."""
    lat, lon = point.get("latitude"), point.get("longitude")
    if point.get("coordinate_system", "WGS84") != "WGS84":
        raise ValueError("Open-Meteo Air Quality requires WGS84 coordinates")
    if _finite(lat, -90, 90) is None or _finite(lon, -180, 180) is None:
        raise ValueError("Invalid coordinates for air quality")
    params = {
        "latitude": lat,
        "longitude": lon,
        "timezone": "auto",
        "current": "us_aqi,pm2_5,pm10,ozone,nitrogen_dioxide",
    }
    raw = request_fn("https://air-quality-api.open-meteo.com/v1/air-quality?" + urlencode(params), timeout=8)
    current = raw.get("current") if isinstance(raw, dict) else None
    if not isinstance(current, dict):
        return None
    us_aqi = _finite(current.get("us_aqi"), 0, 500)
    pm2_5 = _finite(current.get("pm2_5"), 0, 1000)
    pm10 = _finite(current.get("pm10"), 0, 2000)
    ozone = _finite(current.get("ozone"), 0, 1000)
    no2 = _finite(current.get("nitrogen_dioxide"), 0, 1000)
    if all(v is None for v in (us_aqi, pm2_5, pm10, ozone, no2)):
        return None
    return {
        "source": "Open-Meteo Air Quality",
        "time": str(current.get("time") or ""),
        "us_aqi": int(round(us_aqi)) if us_aqi is not None else None,
        "category": aqi_category(us_aqi),
        "pm2_5": pm2_5,
        "pm10": pm10,
        "ozone": ozone,
        "no2": no2,
    }


def _resolve_zone(tz_name):
    if tz_name:
        try:
            return ZoneInfo(str(tz_name))
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return timezone.utc


def fetch_met_norway(point, request_fn):
    """Fetch an independent WGS84 backup forecast from MET Norway Locationforecast 2.0."""
    lat, lon = point.get("latitude"), point.get("longitude")
    if point.get("coordinate_system", "WGS84") != "WGS84":
        raise ValueError("MET Norway requires WGS84 coordinates")
    if _finite(lat, -90, 90) is None or _finite(lon, -180, 180) is None:
        raise ValueError("Invalid coordinates for MET Norway")
    url = f"https://api.met.no/weatherapi/locationforecast/2.0/compact?lat={round(float(lat), 4)}&lon={round(float(lon), 4)}"
    raw = request_fn(url, headers={"User-Agent": MET_NO_USER_AGENT}, timeout=12)
    series = ((raw.get("properties") or {}).get("timeseries") or []) if isinstance(raw, dict) else []
    if not isinstance(series, list) or not series:
        raise ValueError("Empty MET Norway timeseries")

    tz_name = point.get("timezone") or ""
    zone = _resolve_zone(tz_name)
    hours = []
    for entry in series[:48]:
        stamp = entry.get("time")
        if not isinstance(stamp, str):
            continue
        try:
            local_dt = datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(zone)
        except ValueError:
            continue
        data = entry.get("data") or {}
        details = (data.get("instant") or {}).get("details") or {}
        next_1h = data.get("next_1_hours") or {}
        wind_ms = _finite(details.get("wind_speed"), 0, 140)
        gust_ms = _finite(details.get("wind_speed_of_gust"), 0, 160)
        precip = _finite((next_1h.get("details") or {}).get("precipitation_amount"), 0, 500)
        hours.append({
            "time": local_dt.isoformat(timespec="minutes"),
            "temp": _finite(details.get("air_temperature"), -100, 70),
            "humidity": _finite(details.get("relative_humidity"), 0, 100),
            "pressure_hpa": _finite(details.get("air_pressure_at_sea_level"), 800, 1150),
            "cloudCover": _finite(details.get("cloud_area_fraction"), 0, 100),
            "wind_kmph": round(wind_ms * 3.6, 1) if wind_ms is not None else None,
            "wind_gust_kmph": round(gust_ms * 3.6, 1) if gust_ms is not None else None,
            "wind_degrees": _finite(details.get("wind_from_direction"), 0, 360),
            "precipitation_mm": precip,
        })
    if not hours:
        raise ValueError("No valid hourly samples in MET Norway response")
    first = hours[0]
    return {
        "source": "MET Norway",
        "data_kind": "Numerical model forecast (MET Norway), not station observations",
        "local_date": first["time"][:10],
        "report_time": first["time"],
        "timezone": tz_name or "UTC",
        "temp": first["temp"],
        "humidity": first["humidity"],
        "pressure_hpa": first["pressure_hpa"],
        "cloudCover": first["cloudCover"],
        "wind_kmph": first["wind_kmph"],
        "wind_gust_kmph": first["wind_gust_kmph"],
        "wind_degrees": first["wind_degrees"],
        "precipitation_mm": first["precipitation_mm"],
        "hours": hours,
        "days": [],
        "alerts": None,
        "raw_response": raw,
    }
