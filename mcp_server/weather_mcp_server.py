"""
Weather-prediction MCP server.

Exposes weather-forecast tools over MCP (Model Context Protocol) so a
Databricks Agent Bricks agent can call them like any other tool:
    - get_current_weather(location)
    - get_forecast(location, days)
    - predict_umbrella_needed(location, date)
    - get_travel_recommendation(location, date)
    - compare_weather(locations)

The tools are backed by the free Open-Meteo API (see weather_client.py) -
no API key or signup required, so there are no secrets to configure for
this app. All HTTP calls and parsing live in weather_client.py; the tool
functions here stay thin, mirroring the alpaca_mcp_server.py /
alpaca_broker.py split from the Day 3 lab this project is modeled on.

Every tool returns {"status": "success", ...} or {"status": "error",
"message": ...} - never a raw stack trace - so the agent can react
sensibly to bad locations or API outages (e.g. ask the user to clarify).

Deploy this as its own Databricks App (same app.yaml + FastMCP entrypoint
pattern documented at
https://docs.databricks.com/aws/en/agents/mcp-tools/custom-mcp), then
register its URL as an external MCP server for Agent Bricks.

Run locally:
    python weather_mcp_server.py
"""

import logging
import os

from fastmcp import FastMCP

import weather_client
from weather_client import LocationNotFoundError, WeatherClientError

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("weather-mcp-server")

mcp = FastMCP("weather-prediction")

# Precipitation-chance threshold (percent) above which the umbrella /
# travel tools flag rain as likely. Overridable per-deployment via env.
RAIN_THRESHOLD_PERCENT = float(os.environ.get("RAIN_THRESHOLD_PERCENT", 40))


def _error(exc: Exception) -> dict:
    """Map adapter exceptions to a clean error dict for the agent."""
    if isinstance(exc, LocationNotFoundError):
        return {
            "status": "error",
            "error_type": "location_not_found",
            "message": f"{exc} Try 'City' or 'City, Country' (e.g. 'Paris, France').",
        }
    if isinstance(exc, WeatherClientError):
        return {"status": "error", "error_type": "weather_api_error", "message": str(exc)}
    logger.exception("Unexpected error")
    return {"status": "error", "error_type": "internal_error", "message": str(exc)}


@mcp.tool
def get_current_weather(location: str, units: str = "imperial") -> dict:
    """
    Get current weather conditions for a location.

    Args:
        location: City name, optionally with region/country to disambiguate,
            e.g. "Chicago" or "Springfield, Illinois" or "Paris, France".
        units: "imperial" (default: F / mph / inches) or "metric"
            (C / km/h / mm). Response key suffixes follow the choice
            (_f/_c, _mph/_kmh, _in/_mm).

    Returns:
        A dict with status, location (resolved place name), units, as_of
        (ISO timestamp), temperature, feels-like, humidity_percent,
        precipitation, conditions (human-readable), wind speed and gusts
        (keys suffixed per `units`). On failure: status "error" with a
        message.
    """
    try:
        return {"status": "success", **weather_client.get_current(location, units)}
    except Exception as exc:
        return _error(exc)


@mcp.tool
def get_forecast(location: str, days: int = 3, units: str = "imperial") -> dict:
    """
    Get a multi-day daily forecast for a location.

    Args:
        location: City name, optionally with region/country, e.g. "Austin"
            or "Austin, Texas".
        days: Number of days to forecast, 1-16 (default 3). Values outside
            that range are clamped.
        units: "imperial" (default: F / mph / inches) or "metric"
            (C / km/h / mm). Response key suffixes follow the choice.

    Returns:
        A dict with status, location (resolved place name), units, days,
        and forecast: a list of per-day dicts with date, conditions,
        high/low temp, precipitation_chance_percent, precipitation total,
        wind max and gusts (keys suffixed per `units`, e.g. high_f or
        high_c). On failure: status "error".
    """
    try:
        return {"status": "success", **weather_client.get_daily_forecast(location, days, units)}
    except Exception as exc:
        return _error(exc)


@mcp.tool
def predict_umbrella_needed(location: str, date: str) -> dict:
    """
    Predict whether to bring an umbrella to a location on a given date.

    Decision logic (not a raw API passthrough): recommends an umbrella when
    the day's max precipitation chance exceeds RAIN_THRESHOLD_PERCENT
    (default 40%), OR the forecast total precipitation exceeds 0.1 inches,
    OR the day's conditions are any rain/drizzle/thunderstorm type. The
    returned dict includes the underlying numbers and the reasoning string
    so the agent can explain the call.

    Args:
        location: City name, optionally with region/country.
        date: ISO date YYYY-MM-DD, from today up to 15 days ahead.

    Returns:
        A dict with status, location, date, umbrella_needed (bool),
        confidence ("high"/"medium"/"low"), reasoning (plain-English
        explanation), and forecast (the day's raw numbers). On failure:
        status "error" with a message.
    """
    try:
        result = weather_client.get_forecast_for_date(location, date)
        day = result["day"]
        chance = day.get("precipitation_chance_percent")
        total = day.get("precipitation_total_in")
        conditions = (day.get("conditions") or "").lower()

        rainy_words = ("rain", "drizzle", "thunderstorm", "showers")
        chance_high = chance is not None and chance > RAIN_THRESHOLD_PERCENT
        total_high = total is not None and total > 0.1
        looks_rainy = any(w in conditions for w in rainy_words)
        umbrella = chance_high or total_high or looks_rainy

        signals = sum([chance_high, total_high, looks_rainy])
        if signals >= 2:
            confidence = "high"
        elif signals == 1:
            confidence = "medium"
        else:
            confidence = "high" if chance is not None and chance <= 15 else "medium"

        reasoning = (
            f"Precipitation chance is {chance}% (threshold {RAIN_THRESHOLD_PERCENT:.0f}%), "
            f"forecast total is {total} in, conditions: {day.get('conditions')}. "
            + ("Bring an umbrella." if umbrella else "You can skip the umbrella.")
        )
        return {
            "status": "success",
            "location": result["location"],
            "date": day["date"],
            "umbrella_needed": umbrella,
            "confidence": confidence,
            "reasoning": reasoning,
            "forecast": day,
        }
    except Exception as exc:
        return _error(exc)


@mcp.tool
def get_travel_recommendation(location: str, date: str) -> dict:
    """
    Give a packing/travel recommendation for a location on a given date.

    Decision logic: classifies the day from the forecast high/low, rain
    chance, and wind - cold below 45F high (coat), cool below 60F
    (jacket), hot above 90F (sun protection, hydration); rain gear when
    precipitation chance exceeds RAIN_THRESHOLD_PERCENT (default 40%);
    wind warning when gusts exceed 30 mph. Combines these into a
    recommendation list plus a one-line summary.

    Args:
        location: City name, optionally with region/country.
        date: ISO date YYYY-MM-DD, from today up to 15 days ahead.

    Returns:
        A dict with status, location, date, summary (one line),
        recommendations (list of strings), and forecast (the day's raw
        numbers). On failure: status "error" with a message.
    """
    try:
        result = weather_client.get_forecast_for_date(location, date)
        day = result["day"]
        high, low = day.get("high_f"), day.get("low_f")
        chance = day.get("precipitation_chance_percent")
        gusts = day.get("wind_gusts_max_mph")

        recs = []
        if high is not None:
            if high < 45:
                recs.append("Pack a warm coat - highs stay below 45F.")
            elif high < 60:
                recs.append("Bring a jacket - highs stay below 60F.")
            elif high > 90:
                recs.append("Expect heat above 90F - sun protection and water recommended.")
        if low is not None and low < 32:
            recs.append("Overnight lows below freezing - layer up for mornings/evenings.")
        if chance is not None and chance > RAIN_THRESHOLD_PERCENT:
            recs.append(f"Rain likely ({chance}% chance) - bring rain gear.")
        if gusts is not None and gusts > 30:
            recs.append(f"Windy - gusts up to {gusts} mph.")
        if not recs:
            recs.append("Mild conditions expected - no special gear needed.")

        summary = (
            f"{day.get('conditions')}, high {high}F / low {low}F, "
            f"{chance}% chance of rain."
        )
        return {
            "status": "success",
            "location": result["location"],
            "date": day["date"],
            "summary": summary,
            "recommendations": recs,
            "forecast": day,
        }
    except Exception as exc:
        return _error(exc)


@mcp.tool
def compare_weather(locations: list[str], days: int = 3, units: str = "imperial") -> dict:
    """
    Compare the forecast across multiple cities side by side.

    Args:
        locations: 2-5 city names, each optionally with region/country,
            e.g. ["Austin, Texas", "Seattle", "Denver"].
        days: Number of days to compare, 1-16 (default 3).
        units: "imperial" (default) or "metric"; forecast key suffixes
            follow the choice.

    Returns:
        A dict with status, comparisons (one entry per location - either
        that location's forecast, same shape as get_forecast, or a
        per-location error; failures don't sink the whole comparison),
        and summary: per-location stats (avg high, max precipitation
        chance, total precipitation) plus two objective rankings -
        "coolest_first" (ascending average high) and "least_rainy_first"
        (ascending max precipitation chance, then total precipitation) -
        so the agent can answer "which city is milder / less rainy"
        without re-deriving the numbers.
    """
    if not locations or len(locations) < 2:
        return {
            "status": "error",
            "error_type": "bad_request",
            "message": "Provide at least 2 locations to compare.",
        }
    comparisons = []
    for loc in locations[:5]:
        try:
            comparisons.append(
                {"status": "success", **weather_client.get_daily_forecast(loc, days, units)}
            )
        except Exception as exc:
            entry = _error(exc)
            entry["location_requested"] = loc
            comparisons.append(entry)
    return {
        "status": "success",
        "comparisons": comparisons,
        "summary": _comparison_summary(comparisons, units),
    }


def _comparison_summary(comparisons: list, units: str) -> dict:
    """Per-location stats + objective rankings for successful comparisons."""
    suffix = "c" if (units or "").strip().lower() == "metric" else "f"
    precip_suffix = "mm" if suffix == "c" else "in"
    high_key = f"high_{suffix}"
    precip_key = f"precipitation_total_{precip_suffix}"

    stats = []
    for comp in comparisons:
        if comp.get("status") != "success":
            continue
        forecast = comp.get("forecast") or []
        highs = [d[high_key] for d in forecast if d.get(high_key) is not None]
        chances = [
            d["precipitation_chance_percent"]
            for d in forecast
            if d.get("precipitation_chance_percent") is not None
        ]
        totals = [d[precip_key] for d in forecast if d.get(precip_key) is not None]
        stats.append(
            {
                "location": comp.get("location"),
                f"avg_high_{suffix}": round(sum(highs) / len(highs), 1) if highs else None,
                "max_precipitation_chance_percent": max(chances) if chances else None,
                f"total_precipitation_{precip_suffix}": round(sum(totals), 3) if totals else None,
            }
        )

    def _num(value, fallback):
        return value if value is not None else fallback

    return {
        "stats": stats,
        "coolest_first": [
            s["location"]
            for s in sorted(stats, key=lambda s: _num(s[f"avg_high_{suffix}"], float("inf")))
        ],
        "least_rainy_first": [
            s["location"]
            for s in sorted(
                stats,
                key=lambda s: (
                    _num(s["max_precipitation_chance_percent"], float("inf")),
                    _num(s[f"total_precipitation_{precip_suffix}"], float("inf")),
                ),
            )
        ],
    }


if __name__ == "__main__":
    # Databricks Apps route external HTTP traffic to this port via app.yaml;
    # streamable-http is the transport Databricks' MCP client/gateway expects.
    port = int(os.getenv("DATABRICKS_APP_PORT", os.getenv("PORT", 8000)))
    mcp.run(transport="http", host="0.0.0.0", port=port)
