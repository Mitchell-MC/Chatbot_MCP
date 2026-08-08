"""
Open-Meteo weather adapter backing the weather MCP server.

This module plays the same role alpaca_broker.py plays in the Day 3
Alpaca lab: it owns every HTTP call and all response parsing, and returns
plain dicts, so the MCP tool functions in weather_mcp_server.py stay thin
passthroughs with docstrings.

Backed by two free Open-Meteo APIs (https://open-meteo.com/):
    - Geocoding:  https://geocoding-api.open-meteo.com/v1/search
    - Forecast:   https://api.open-meteo.com/v1/forecast

Open-Meteo needs no signup and no API key (~10,000 calls/day for
non-commercial use), so there are no secrets to manage for this adapter.
If you later swap in a keyed provider (e.g. WeatherAPI.com), follow the
_secret() / WorkspaceClient().secrets.get_secret() pattern from Day 3's
alpaca_broker.py - never hardcode the key here.

Resilience/behavior notes:
    - Every request sends a descriptive User-Agent and retries transient
      failures (network errors, 5xx) up to _MAX_ATTEMPTS with exponential
      backoff. 4xx responses are permanent and fail immediately.
    - Geocode results are cached in-process for _GEOCODE_CACHE_TTL_SECONDS
      to avoid re-resolving the same location repeatedly in one session.
    - Units: functions that render weather accept units="imperial"
      (default: F / mph / inch) or units="metric" (C / km/h / mm); the
      unit system is reflected in the response key suffixes (_f/_c,
      _mph/_kmh, _in/_mm) and in a "units" field.
      get_forecast_for_date() always returns imperial because the
      prediction thresholds in weather_mcp_server.py are defined in F/in.

All functions raise WeatherClientError (or its LocationNotFoundError
subclass) on failure; the MCP server layer catches these and returns
clean {"status": "error", ...} dicts to the agent instead of stack traces.
"""

import datetime as _dt
import time
from typing import Optional

import requests

GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"

_TIMEOUT_SECONDS = 10
_MAX_ATTEMPTS = 3
_BACKOFF_BASE_SECONDS = 0.5
_USER_AGENT = "weather-mcp-agent/1.0 (+https://github.com/Mitchell-MC/Chatbot_MCP)"
_GEOCODE_CACHE_TTL_SECONDS = 600

# Unit presets: Open-Meteo request params plus the response-key suffixes
# each system uses, so callers always know units from the key names.
_UNIT_PRESETS = {
    "imperial": {
        "api_params": {
            "temperature_unit": "fahrenheit",
            "wind_speed_unit": "mph",
            "precipitation_unit": "inch",
        },
        "temp": "f",
        "wind": "mph",
        "precip": "in",
    },
    "metric": {
        "api_params": {
            "temperature_unit": "celsius",
            "wind_speed_unit": "kmh",
            "precipitation_unit": "mm",
        },
        "temp": "c",
        "wind": "kmh",
        "precip": "mm",
    },
}

# WMO weather interpretation codes -> human-readable conditions
# (per the code table published in Open-Meteo's forecast API docs).
_WMO_CODES = {
    0: "Clear sky",
    1: "Mainly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Fog",
    48: "Depositing rime fog",
    51: "Light drizzle",
    53: "Moderate drizzle",
    55: "Dense drizzle",
    56: "Light freezing drizzle",
    57: "Dense freezing drizzle",
    61: "Slight rain",
    63: "Moderate rain",
    65: "Heavy rain",
    66: "Light freezing rain",
    67: "Heavy freezing rain",
    71: "Slight snowfall",
    73: "Moderate snowfall",
    75: "Heavy snowfall",
    77: "Snow grains",
    80: "Slight rain showers",
    81: "Moderate rain showers",
    82: "Violent rain showers",
    85: "Slight snow showers",
    86: "Heavy snow showers",
    95: "Thunderstorm",
    96: "Thunderstorm with slight hail",
    99: "Thunderstorm with heavy hail",
}

_geocode_cache: dict = {}


class WeatherClientError(Exception):
    """Base error for any Open-Meteo request/parsing failure."""


class LocationNotFoundError(WeatherClientError):
    """Raised when the geocoder cannot resolve the requested location."""


def _resolve_units(units: Optional[str]) -> tuple:
    """Return (canonical_name, preset) or raise on an unknown unit system."""
    name = (units or "imperial").strip().lower()
    preset = _UNIT_PRESETS.get(name)
    if preset is None:
        raise WeatherClientError(
            f"Unknown units {units!r}: expected 'imperial' or 'metric'."
        )
    return name, preset


def _describe_wmo(code) -> str:
    if code is None:
        return "Unknown"
    return _WMO_CODES.get(int(code), f"Unknown (WMO code {code})")


def _get_json(url: str, params: dict) -> dict:
    """GET with retry/backoff on transient failures. 4xx fails immediately."""
    last_exc = None
    for attempt in range(_MAX_ATTEMPTS):
        try:
            response = requests.get(
                url,
                params=params,
                timeout=_TIMEOUT_SECONDS,
                headers={"User-Agent": _USER_AGENT},
            )
            response.raise_for_status()
            return response.json()
        except requests.RequestException as exc:
            last_exc = exc
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status is not None and 400 <= status < 500:
                break  # client error: retrying won't help
            if attempt < _MAX_ATTEMPTS - 1:
                time.sleep(_BACKOFF_BASE_SECONDS * (2 ** attempt))
    raise WeatherClientError(f"Open-Meteo request failed: {last_exc}") from last_exc


def geocode(location: str) -> dict:
    """
    Resolve a free-text location (city name, optionally "City, Country")
    to lat/lon via Open-Meteo's geocoding API. Results are cached for
    _GEOCODE_CACHE_TTL_SECONDS.

    Returns a dict with name, region, country, latitude, longitude,
    timezone. Raises LocationNotFoundError if nothing matches.
    """
    location = (location or "").strip()
    if not location:
        raise LocationNotFoundError("Location must be a non-empty string.")

    cache_key = location.lower()
    now = time.monotonic()
    hit = _geocode_cache.get(cache_key)
    if hit is not None and now - hit[0] < _GEOCODE_CACHE_TTL_SECONDS:
        return dict(hit[1])

    # The geocoder matches on the place name only, so split off any
    # ", state/country" suffix and use it to filter the candidates.
    parts = [p.strip() for p in location.split(",") if p.strip()]
    name, qualifier = parts[0], " ".join(parts[1:]).lower()

    data = _get_json(GEOCODING_URL, {"name": name, "count": 5, "language": "en", "format": "json"})
    results = data.get("results") or []
    if not results:
        raise LocationNotFoundError(f"No location found matching {location!r}.")

    match = results[0]
    if qualifier:
        for candidate in results:
            haystack = " ".join(
                str(candidate.get(key, ""))
                for key in ("admin1", "country", "country_code")
            ).lower()
            if qualifier in haystack:
                match = candidate
                break

    result = {
        "name": match.get("name"),
        "region": match.get("admin1"),
        "country": match.get("country"),
        "latitude": match["latitude"],
        "longitude": match["longitude"],
        "timezone": match.get("timezone", "auto"),
    }
    _geocode_cache[cache_key] = (now, dict(result))
    return result


def get_current(location: str, units: str = "imperial") -> dict:
    """Current conditions for a location: temp, humidity, wind, conditions."""
    units_name, preset = _resolve_units(units)
    place = geocode(location)
    params = {
        "latitude": place["latitude"],
        "longitude": place["longitude"],
        "timezone": place["timezone"],
        "current": ",".join(
            [
                "temperature_2m",
                "apparent_temperature",
                "relative_humidity_2m",
                "precipitation",
                "weather_code",
                "wind_speed_10m",
                "wind_gusts_10m",
            ]
        ),
    }
    params.update(preset["api_params"])
    data = _get_json(FORECAST_URL, params)
    current = data.get("current") or {}
    t, w, p = preset["temp"], preset["wind"], preset["precip"]
    return {
        "location": _format_place(place),
        "units": units_name,
        "as_of": current.get("time"),
        f"temperature_{t}": current.get("temperature_2m"),
        f"feels_like_{t}": current.get("apparent_temperature"),
        "humidity_percent": current.get("relative_humidity_2m"),
        f"precipitation_{p}": current.get("precipitation"),
        "conditions": _describe_wmo(current.get("weather_code")),
        f"wind_speed_{w}": current.get("wind_speed_10m"),
        f"wind_gusts_{w}": current.get("wind_gusts_10m"),
    }


def get_daily_forecast(location: str, days: int = 3, units: str = "imperial") -> dict:
    """
    Daily forecast for the next `days` days (1-16): high/low temp,
    precipitation chance and totals, wind, and conditions per day.
    """
    units_name, preset = _resolve_units(units)
    days = max(1, min(int(days), 16))
    place = geocode(location)
    params = {
        "latitude": place["latitude"],
        "longitude": place["longitude"],
        "timezone": place["timezone"],
        "forecast_days": days,
        "daily": ",".join(
            [
                "weather_code",
                "temperature_2m_max",
                "temperature_2m_min",
                "precipitation_probability_max",
                "precipitation_sum",
                "wind_speed_10m_max",
                "wind_gusts_10m_max",
            ]
        ),
    }
    params.update(preset["api_params"])
    data = _get_json(FORECAST_URL, params)
    daily = data.get("daily") or {}
    dates = daily.get("time") or []
    t, w, p = preset["temp"], preset["wind"], preset["precip"]
    forecast = []
    for i, date in enumerate(dates):
        forecast.append(
            {
                "date": date,
                "conditions": _describe_wmo(_at(daily, "weather_code", i)),
                f"high_{t}": _at(daily, "temperature_2m_max", i),
                f"low_{t}": _at(daily, "temperature_2m_min", i),
                "precipitation_chance_percent": _at(daily, "precipitation_probability_max", i),
                f"precipitation_total_{p}": _at(daily, "precipitation_sum", i),
                f"wind_max_{w}": _at(daily, "wind_speed_10m_max", i),
                f"wind_gusts_max_{w}": _at(daily, "wind_gusts_10m_max", i),
            }
        )
    return {
        "location": _format_place(place),
        "units": units_name,
        "days": len(forecast),
        "forecast": forecast,
    }


def get_forecast_for_date(location: str, date: str) -> dict:
    """
    The single daily-forecast entry for an ISO date (YYYY-MM-DD), which
    must fall within today..today+15. Raises WeatherClientError if the
    date is malformed or out of the forecastable window.

    Always imperial: the prediction/recommendation thresholds in
    weather_mcp_server.py are defined in F / inches / mph.
    """
    try:
        target = _dt.date.fromisoformat(date.strip())
    except (ValueError, AttributeError) as exc:
        raise WeatherClientError(
            f"Invalid date {date!r}: expected ISO format YYYY-MM-DD."
        ) from exc

    today = _dt.date.today()
    offset = (target - today).days
    if offset < 0:
        raise WeatherClientError(
            f"{target.isoformat()} is in the past; only today through "
            f"{(today + _dt.timedelta(days=15)).isoformat()} can be forecast."
        )
    if offset > 15:
        raise WeatherClientError(
            f"{target.isoformat()} is more than 16 days out; Open-Meteo "
            f"forecasts at most 16 days ahead."
        )

    result = get_daily_forecast(location, days=offset + 1, units="imperial")
    for day in result["forecast"]:
        if day["date"] == target.isoformat():
            return {"location": result["location"], "day": day}
    raise WeatherClientError(
        f"No forecast entry returned for {target.isoformat()} at {location!r}."
    )


def _at(daily: dict, key: str, index: int) -> Optional[float]:
    values = daily.get(key) or []
    return values[index] if index < len(values) else None


def _format_place(place: dict) -> str:
    parts = [place.get("name"), place.get("region"), place.get("country")]
    return ", ".join(p for p in parts if p)
