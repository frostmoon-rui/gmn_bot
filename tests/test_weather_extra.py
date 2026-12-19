import io
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import URLError

from PIL import Image

from weather_dashboard import spaced_ticks
from weather_delivery import render_report
from weather_extra_sources import MET_NO_USER_AGENT, aqi_category, fetch_air_quality, fetch_met_norway
from weather_providers import merge_weather, request_json
from weather_report import format_weather
from weather_status import LABELS as STATUS_LABELS, provider_name


class AirQualityTests(unittest.TestCase):
    def test_aqi_category_thresholds(self):
        self.assertIsNone(aqi_category(None))
        self.assertEqual(aqi_category(0), "Good")
        self.assertEqual(aqi_category(50), "Good")
        self.assertEqual(aqi_category(51), "Moderate")
        self.assertEqual(aqi_category(100), "Moderate")
        self.assertEqual(aqi_category(101), "Sensitive")
        self.assertEqual(aqi_category(150), "Sensitive")
        self.assertEqual(aqi_category(151), "Unhealthy")
        self.assertEqual(aqi_category(200), "Unhealthy")
        self.assertEqual(aqi_category(201), "Very unhealthy")
        self.assertEqual(aqi_category(300), "Very unhealthy")
        self.assertEqual(aqi_category(301), "Hazardous")

    def test_fetch_air_quality_valid(self):
        seen = []

        def fake_request(url, timeout=8):
            seen.append((url, timeout))
            return {
                "current": {
                    "time": "2026-12-19T21:00",
                    "us_aqi": 74.4,
                    "pm2_5": 23.2,
                    "pm10": 41.0,
                    "ozone": 38.5,
                    "nitrogen_dioxide": 19.1,
                }
            }

        result = fetch_air_quality({"latitude": 30.65, "longitude": 104.06}, fake_request)
        self.assertEqual(result["source"], "Open-Meteo Air Quality")
        self.assertEqual(result["us_aqi"], 74)
        self.assertEqual(result["category"], "Moderate")
        self.assertEqual(result["pm2_5"], 23.2)
        self.assertEqual(result["pm10"], 41.0)
        self.assertEqual(result["ozone"], 38.5)
        self.assertEqual(result["no2"], 19.1)
        self.assertIn("air-quality-api.open-meteo.com/v1/air-quality", seen[0][0])

    def test_fetch_air_quality_rejects_bad_values_and_coords(self):
        def bad_values(url, timeout=8):
            return {
                "current": {
                    "us_aqi": True,
                    "pm2_5": float("nan"),
                    "pm10": 99999,
                    "ozone": -5,
                    "nitrogen_dioxide": "20",
                }
            }

        self.assertIsNone(fetch_air_quality({"latitude": 30.65, "longitude": 104.06}, bad_values))
        with self.assertRaises(ValueError):
            fetch_air_quality({"latitude": 30.65, "longitude": 104.06, "coordinate_system": "GCJ-02"}, bad_values)
        with self.assertRaises(ValueError):
            fetch_air_quality({"latitude": 999, "longitude": 104.06}, bad_values)


class MetNorwayTests(unittest.TestCase):
    def test_fetch_met_norway_converts_units_and_timezone(self):
        seen = []

        def fake_request(url, headers=None, timeout=12):
            seen.append((url, headers, timeout))
            return {
                "properties": {
                    "timeseries": [
                        {
                            "time": "2026-12-19T16:00:00Z",
                            "data": {
                                "instant": {
                                    "details": {
                                        "air_temperature": 6.5,
                                        "relative_humidity": 78.0,
                                        "air_pressure_at_sea_level": 1021.3,
                                        "cloud_area_fraction": 45.0,
                                        "wind_speed": 2.5,
                                        "wind_speed_of_gust": 5.0,
                                        "wind_from_direction": 135.0,
                                    }
                                },
                                "next_1_hours": {"details": {"precipitation_amount": 0.4}},
                            },
                        }
                    ]
                }
            }

        result = fetch_met_norway(
            {"latitude": 30.65, "longitude": 104.06, "timezone": "Asia/Shanghai"},
            fake_request,
        )
        self.assertEqual(seen[0][1], {"User-Agent": MET_NO_USER_AGENT})
        self.assertIn("api.met.no/weatherapi/locationforecast/2.0/compact", seen[0][0])
        self.assertEqual(result["source"], "MET Norway")
        self.assertEqual(result["local_date"], "2026-12-20")
        self.assertEqual(result["report_time"], "2026-12-20T00:00+08:00")
        self.assertEqual(result["wind_kmph"], 9.0)
        self.assertEqual(result["wind_gust_kmph"], 18.0)
        self.assertEqual(result["precipitation_mm"], 0.4)
        self.assertEqual(len(result["hours"]), 1)

    def test_fetch_met_norway_errors(self):
        with self.assertRaises(ValueError):
            fetch_met_norway({"latitude": 30.65, "longitude": 104.06, "coordinate_system": "GCJ-02"}, lambda *a, **kw: {})
        with self.assertRaises(ValueError):
            fetch_met_norway({"latitude": 30.65, "longitude": 104.06}, lambda *a, **kw: {"properties": {"timeseries": []}})


class WeatherIntegrationTests(unittest.TestCase):
    def test_merge_preserves_air_quality_and_uv_kind_independently(self):
        merged = merge_weather([
            (
                "Open-Meteo",
                {
                    "source": "Open-Meteo",
                    "local_date": "2026-12-19",
                    "temp": 10,
                    "air_quality": {"us_aqi": 74, "category": "Moderate", "pm2_5": 23.2},
                },
            ),
            (
                "MET Norway",
                {
                    "source": "MET Norway",
                    "local_date": "2026-12-19",
                    "humidity": 68,
                    "uv": 3,
                    "uv_kind": "daily maximum",
                },
            ),
        ])
        self.assertEqual(merged["air_quality"]["us_aqi"], 74)
        self.assertEqual(merged["uv_kind"], "daily maximum")
        self.assertEqual(merged["humidity"], 68)
        self.assertEqual(provider_name("MET Norway", STATUS_LABELS), "MET Norway")

    def test_spaced_ticks_prevents_vertical_overlap(self):
        ticks = [0, 0.02, 0.04, 0.06, 0.08, 0.1]
        yy = lambda val: 200 - (val / 0.1) * 100
        kept = spaced_ticks(ticks, yy, min_gap=38)
        self.assertEqual(kept[0], 0)
        self.assertEqual(kept[-1], 0.1)
        for first, second in zip(kept, kept[1:]):
            self.assertGreaterEqual(abs(yy(first) - yy(second)), 38)

    def test_request_json_failover_for_aq_and_met_no(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b'{"ok": true}'
        with (
            patch("weather_providers.urllib.request.getproxies", return_value={"https": "http://127.0.0.1:7897"}),
            patch("weather_providers.urllib.request.build_opener") as build,
            patch("weather_providers.time.sleep"),
        ):
            connection = build.return_value.open
            connection.side_effect = [URLError(TimeoutError()), response]
            self.assertTrue(request_json("https://api.met.no/weatherapi/locationforecast/2.0/compact?lat=30&lon=104", headers={"User-Agent": MET_NO_USER_AGENT})["ok"])
            self.assertEqual(connection.call_count, 2)
            self.assertEqual(connection.call_args_list[0].args[0].get_header("User-agent"), MET_NO_USER_AGENT)

            connection.reset_mock()
            connection.side_effect = [URLError(TimeoutError()), response]
            self.assertTrue(request_json("https://air-quality-api.open-meteo.com/v1/air-quality?latitude=30&longitude=104")["ok"])
            self.assertEqual(connection.call_count, 2)

    def test_report_and_dashboard_include_air_quality_today_only(self):
        from tools.preview_weather_dashboard import fixture

        data = fixture()
        data["air_quality"] = {"us_aqi": 74, "category": "Moderate", "pm2_5": 23.2, "pm10": 41.0}
        today_report = format_weather(data, "today")
        tomorrow_report = format_weather(data, "tomorrow")
        self.assertIn("AQI 74 (Moderate)", str(today_report))
        self.assertIn("PM2.5 23.2", str(today_report))
        self.assertNotIn("AQI 74", str(tomorrow_report))

        png = render_report(today_report)
        image = Image.open(io.BytesIO(png))
        self.assertEqual(image.width, 1800)
        self.assertGreater(image.height, 800)


if __name__ == "__main__":
    unittest.main()
