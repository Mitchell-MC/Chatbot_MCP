"""
Unit tests for the MCP server's prediction/recommendation logic and the
compare_weather summary. fastmcp (which needs Python 3.10+) is stubbed so
the tools can be called as plain functions; weather_client calls are
mocked so no network is involved.

    python -m unittest discover tests -v
"""

import os
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "mcp_server"))

# Stub fastmcp before importing the server: FastMCP.tool is an identity
# decorator so @mcp.tool leaves plain callables behind.
if "fastmcp" not in sys.modules:
    _stub = types.ModuleType("fastmcp")

    class _FastMCP:
        def __init__(self, name):
            self.name = name

        def tool(self, fn):
            return fn

        def run(self, **kwargs):
            raise NotImplementedError("stub")

    _stub.FastMCP = _FastMCP
    sys.modules["fastmcp"] = _stub

import weather_client
import weather_mcp_server as server


def _day(**overrides):
    day = {
        "date": "2026-08-10",
        "conditions": "Clear sky",
        "high_f": 75.0,
        "low_f": 60.0,
        "precipitation_chance_percent": 5,
        "precipitation_total_in": 0.0,
        "wind_max_mph": 8.0,
        "wind_gusts_max_mph": 12.0,
    }
    day.update(overrides)
    return day


def _forecast_result(**overrides):
    return {"location": "Testville, TS, Testland", "day": _day(**overrides)}


class UmbrellaTests(unittest.TestCase):
    def _predict(self, **overrides):
        with mock.patch.object(
            server.weather_client, "get_forecast_for_date",
            return_value=_forecast_result(**overrides),
        ):
            return server.predict_umbrella_needed("Testville", "2026-08-10")

    def test_high_chance_and_total_high_confidence(self):
        result = self._predict(
            precipitation_chance_percent=53,
            precipitation_total_in=0.681,
            conditions="Thunderstorm with slight hail",
        )
        self.assertTrue(result["umbrella_needed"])
        self.assertEqual(result["confidence"], "high")

    def test_dry_day_no_umbrella(self):
        result = self._predict(precipitation_chance_percent=3)
        self.assertFalse(result["umbrella_needed"])
        self.assertEqual(result["confidence"], "high")

    def test_rainy_conditions_alone_trigger_medium(self):
        result = self._predict(
            precipitation_chance_percent=20, conditions="Light drizzle"
        )
        self.assertTrue(result["umbrella_needed"])
        self.assertEqual(result["confidence"], "medium")

    def test_chance_at_threshold_does_not_trigger(self):
        result = self._predict(
            precipitation_chance_percent=int(server.RAIN_THRESHOLD_PERCENT)
        )
        self.assertFalse(result["umbrella_needed"])

    def test_error_maps_cleanly(self):
        with mock.patch.object(
            server.weather_client, "get_forecast_for_date",
            side_effect=weather_client.LocationNotFoundError("No location found"),
        ):
            result = server.predict_umbrella_needed("Xxqzzyblorp", "2026-08-10")
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["error_type"], "location_not_found")


class TravelRecommendationTests(unittest.TestCase):
    def _recommend(self, **overrides):
        with mock.patch.object(
            server.weather_client, "get_forecast_for_date",
            return_value=_forecast_result(**overrides),
        ):
            return server.get_travel_recommendation("Testville", "2026-08-10")

    def _joined(self, result):
        return " ".join(result["recommendations"])

    def test_heat_warning(self):
        self.assertIn("heat above 90F", self._joined(self._recommend(high_f=98.2)))

    def test_coat_below_45(self):
        self.assertIn("warm coat", self._joined(self._recommend(high_f=40.0, low_f=30.0)))

    def test_jacket_below_60(self):
        self.assertIn("jacket", self._joined(self._recommend(high_f=55.0, low_f=45.0)))

    def test_freezing_low_layers(self):
        self.assertIn("below freezing", self._joined(self._recommend(high_f=40.0, low_f=20.0)))

    def test_rain_gear_above_threshold(self):
        self.assertIn("rain gear", self._joined(self._recommend(precipitation_chance_percent=60)))

    def test_wind_warning(self):
        self.assertIn("gusts", self._joined(self._recommend(wind_gusts_max_mph=35.0)))

    def test_mild_day_default_message(self):
        self.assertIn("Mild conditions", self._joined(self._recommend(low_f=62.0)))


class CompareSummaryTests(unittest.TestCase):
    def _forecasts(self, loc):
        data = {
            "Coolville": {
                "location": "Coolville", "units": "imperial", "days": 2,
                "forecast": [
                    _day(high_f=70.0, precipitation_chance_percent=5, precipitation_total_in=0.0),
                    _day(high_f=72.0, precipitation_chance_percent=10, precipitation_total_in=0.1),
                ],
            },
            "Hotville": {
                "location": "Hotville", "units": "imperial", "days": 2,
                "forecast": [
                    _day(high_f=98.0, precipitation_chance_percent=40, precipitation_total_in=0.2),
                    _day(high_f=99.0, precipitation_chance_percent=61, precipitation_total_in=0.5),
                ],
            },
        }
        return data[loc]

    def test_rankings_and_stats(self):
        with mock.patch.object(
            server.weather_client, "get_daily_forecast",
            side_effect=lambda loc, days, units: self._forecasts(loc),
        ):
            result = server.compare_weather(["Hotville", "Coolville"], 2)
        summary = result["summary"]
        self.assertEqual(summary["coolest_first"], ["Coolville", "Hotville"])
        self.assertEqual(summary["least_rainy_first"], ["Coolville", "Hotville"])
        cool = next(s for s in summary["stats"] if s["location"] == "Coolville")
        self.assertEqual(cool["avg_high_f"], 71.0)
        self.assertEqual(cool["max_precipitation_chance_percent"], 10)
        self.assertEqual(cool["total_precipitation_in"], 0.1)

    def test_failed_location_excluded_from_summary(self):
        def side_effect(loc, days, units):
            if loc == "Xxqzzyblorp":
                raise weather_client.LocationNotFoundError("No location found")
            return self._forecasts(loc)

        with mock.patch.object(
            server.weather_client, "get_daily_forecast", side_effect=side_effect
        ):
            result = server.compare_weather(["Coolville", "Xxqzzyblorp"], 2)
        self.assertEqual(result["status"], "success")
        statuses = [c["status"] for c in result["comparisons"]]
        self.assertEqual(statuses, ["success", "error"])
        self.assertEqual(len(result["summary"]["stats"]), 1)

    def test_too_few_locations(self):
        result = server.compare_weather(["OnlyOne"], 2)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["error_type"], "bad_request")


if __name__ == "__main__":
    unittest.main()
