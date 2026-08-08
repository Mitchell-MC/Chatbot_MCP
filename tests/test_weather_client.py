"""
Unit tests for the Open-Meteo adapter (no network: _get_json / requests
are mocked). Run from the repo root:

    python -m unittest discover tests -v
"""

import datetime
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "mcp_server"))

import requests

import weather_client as wc

SPRINGFIELDS = {
    "results": [
        {
            "name": "Springfield", "admin1": "Missouri", "country": "United States",
            "country_code": "US", "latitude": 37.2, "longitude": -93.3,
            "timezone": "America/Chicago",
        },
        {
            "name": "Springfield", "admin1": "Illinois", "country": "United States",
            "country_code": "US", "latitude": 39.8, "longitude": -89.6,
            "timezone": "America/Chicago",
        },
    ]
}


class GeocodeTests(unittest.TestCase):
    def setUp(self):
        wc._geocode_cache.clear()

    def test_first_result_wins_without_qualifier(self):
        with mock.patch.object(wc, "_get_json", return_value=SPRINGFIELDS):
            self.assertEqual(wc.geocode("Springfield")["region"], "Missouri")

    def test_qualifier_disambiguates(self):
        with mock.patch.object(wc, "_get_json", return_value=SPRINGFIELDS):
            self.assertEqual(wc.geocode("Springfield, Illinois")["region"], "Illinois")

    def test_unknown_location_raises(self):
        with mock.patch.object(wc, "_get_json", return_value={"results": []}):
            with self.assertRaises(wc.LocationNotFoundError):
                wc.geocode("Xxqzzyblorp")

    def test_empty_location_raises(self):
        with self.assertRaises(wc.LocationNotFoundError):
            wc.geocode("   ")

    def test_cache_avoids_second_lookup(self):
        with mock.patch.object(wc, "_get_json", return_value=SPRINGFIELDS) as m:
            wc.geocode("Springfield")
            wc.geocode("springfield")  # cache key is case-insensitive
            self.assertEqual(m.call_count, 1)
            wc.geocode("Springfield, Illinois")  # different key -> new lookup
            self.assertEqual(m.call_count, 2)

    def test_cache_expires(self):
        with mock.patch.object(wc, "_get_json", return_value=SPRINGFIELDS) as m:
            wc.geocode("Springfield")
            key = "springfield"
            stamp, value = wc._geocode_cache[key]
            wc._geocode_cache[key] = (stamp - wc._GEOCODE_CACHE_TTL_SECONDS - 1, value)
            wc.geocode("Springfield")
            self.assertEqual(m.call_count, 2)


class DateWindowTests(unittest.TestCase):
    def test_malformed_date(self):
        with self.assertRaisesRegex(wc.WeatherClientError, "Invalid date"):
            wc.get_forecast_for_date("Chicago", "garbage")

    def test_past_date(self):
        with self.assertRaisesRegex(wc.WeatherClientError, "in the past"):
            wc.get_forecast_for_date("Chicago", "2000-01-01")

    def test_beyond_horizon(self):
        far = (datetime.date.today() + datetime.timedelta(days=16)).isoformat()
        with self.assertRaisesRegex(wc.WeatherClientError, "more than 16 days"):
            wc.get_forecast_for_date("Chicago", far)

    def test_valid_date_returns_matching_day(self):
        tomorrow = (datetime.date.today() + datetime.timedelta(days=1)).isoformat()
        fake = {
            "location": "Chicago, Illinois, United States",
            "units": "imperial",
            "days": 2,
            "forecast": [
                {"date": datetime.date.today().isoformat(), "high_f": 80.0},
                {"date": tomorrow, "high_f": 85.0},
            ],
        }
        with mock.patch.object(wc, "get_daily_forecast", return_value=fake):
            result = wc.get_forecast_for_date("Chicago", tomorrow)
        self.assertEqual(result["day"]["date"], tomorrow)
        self.assertEqual(result["day"]["high_f"], 85.0)


class WmoMappingTests(unittest.TestCase):
    def test_known_codes(self):
        self.assertEqual(wc._describe_wmo(0), "Clear sky")
        self.assertEqual(wc._describe_wmo(95), "Thunderstorm")
        self.assertEqual(wc._describe_wmo(51), "Light drizzle")

    def test_none_and_unknown(self):
        self.assertEqual(wc._describe_wmo(None), "Unknown")
        self.assertEqual(wc._describe_wmo(42), "Unknown (WMO code 42)")


class RetryTests(unittest.TestCase):
    def test_retries_transient_then_succeeds(self):
        ok = mock.Mock()
        ok.raise_for_status.return_value = None
        ok.json.return_value = {"ok": True}
        side_effects = [requests.ConnectionError("boom"), requests.ConnectionError("boom"), ok]
        with mock.patch.object(wc.requests, "get", side_effect=side_effects) as m, \
                mock.patch.object(wc.time, "sleep") as sleep:
            self.assertEqual(wc._get_json("http://x", {}), {"ok": True})
        self.assertEqual(m.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_no_retry_on_4xx(self):
        resp = mock.Mock(status_code=404)
        err = requests.HTTPError("404", response=resp)
        bad = mock.Mock()
        bad.raise_for_status.side_effect = err
        with mock.patch.object(wc.requests, "get", return_value=bad) as m, \
                mock.patch.object(wc.time, "sleep") as sleep:
            with self.assertRaises(wc.WeatherClientError):
                wc._get_json("http://x", {})
        self.assertEqual(m.call_count, 1)
        self.assertEqual(sleep.call_count, 0)

    def test_gives_up_after_max_attempts(self):
        with mock.patch.object(wc.requests, "get", side_effect=requests.ConnectionError("boom")) as m, \
                mock.patch.object(wc.time, "sleep"):
            with self.assertRaises(wc.WeatherClientError):
                wc._get_json("http://x", {})
        self.assertEqual(m.call_count, wc._MAX_ATTEMPTS)

    def test_sends_user_agent(self):
        ok = mock.Mock()
        ok.raise_for_status.return_value = None
        ok.json.return_value = {}
        with mock.patch.object(wc.requests, "get", return_value=ok) as m:
            wc._get_json("http://x", {})
        self.assertEqual(m.call_args.kwargs["headers"]["User-Agent"], wc._USER_AGENT)


class UnitsTests(unittest.TestCase):
    def setUp(self):
        wc._geocode_cache.clear()
        self.place = {
            "name": "Paris", "region": None, "country": "France",
            "latitude": 48.85, "longitude": 2.35, "timezone": "Europe/Paris",
        }

    def test_invalid_units_raises(self):
        with self.assertRaisesRegex(wc.WeatherClientError, "Unknown units"):
            wc.get_daily_forecast("Paris", 3, units="kelvin")

    def test_metric_forecast_keys(self):
        daily = {
            "daily": {
                "time": ["2026-08-09"],
                "weather_code": [61],
                "temperature_2m_max": [24.5],
                "temperature_2m_min": [15.1],
                "precipitation_probability_max": [70],
                "precipitation_sum": [6.4],
                "wind_speed_10m_max": [20.0],
                "wind_gusts_10m_max": [38.0],
            }
        }
        with mock.patch.object(wc, "geocode", return_value=self.place), \
                mock.patch.object(wc, "_get_json", return_value=daily) as m:
            result = wc.get_daily_forecast("Paris", 1, units="metric")
        self.assertEqual(result["units"], "metric")
        day = result["forecast"][0]
        self.assertEqual(day["high_c"], 24.5)
        self.assertEqual(day["precipitation_total_mm"], 6.4)
        self.assertEqual(day["wind_max_kmh"], 20.0)
        self.assertNotIn("high_f", day)
        self.assertEqual(m.call_args.args[1]["temperature_unit"], "celsius")

    def test_imperial_current_keys(self):
        current = {
            "current": {
                "time": "2026-08-09T12:00", "temperature_2m": 75.0,
                "apparent_temperature": 78.0, "relative_humidity_2m": 50,
                "precipitation": 0.0, "weather_code": 1,
                "wind_speed_10m": 5.0, "wind_gusts_10m": 9.0,
            }
        }
        with mock.patch.object(wc, "geocode", return_value=self.place), \
                mock.patch.object(wc, "_get_json", return_value=current):
            result = wc.get_current("Paris")
        self.assertEqual(result["units"], "imperial")
        self.assertEqual(result["temperature_f"], 75.0)
        self.assertEqual(result["wind_speed_mph"], 5.0)
        self.assertNotIn("temperature_c", result)


if __name__ == "__main__":
    unittest.main()
