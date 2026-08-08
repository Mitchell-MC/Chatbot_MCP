# Weather-Prediction MCP Server + Agent Bricks Agent

Bootcamp submission (2026-08-08), modeled on Day 3's Alpaca paper-trading
lab (`databricks-lakebase-app-day-3`): a FastMCP server exposing
weather-forecast tools, deployed as a Databricks App, wired to a
Databricks Agent Bricks agent that answers natural-language weather
questions and makes simple predictions/recommendations.

**Deployed MCP server (Databricks App):**
`https://weather-mcp-7474652845909285.aws.databricksapps.com` — MCP
endpoint at `/mcp` (streamable HTTP), deployed 2026-08-08 via
`databricks apps create weather-mcp` + `databricks apps deploy`, all 5
tools verified over the wire.

## Weather API + auth method

**[Open-Meteo](https://open-meteo.com/)** — no signup, no API key
(~10,000 calls/day non-commercial). Two endpoints:

- Geocoding: `https://geocoding-api.open-meteo.com/v1/search` (free-text location → lat/lon)
- Forecast: `https://api.open-meteo.com/v1/forecast` (current + up to 16-day daily)

Because Open-Meteo is keyless, **there are no secrets in this project at
all** — nothing to store in a Databricks secret scope, nothing that could
leak into git. If you swap in a keyed provider (e.g. WeatherAPI.com),
store the key with `databricks secrets put-secret` and read it via
`WorkspaceClient().secrets.get_secret()` following the `_secret()`
pattern in Day 3's `alpaca_broker.py` — never hardcode it.

## Architecture

```
Agent Bricks agent --(MCP tool calls, streamable HTTP)--> mcp_server/weather_mcp_server.py
                                                                     |
                                                          weather_client.py (adapter)
                                                                     |  (REST, no auth)
                                                          Open-Meteo geocoding + forecast APIs
```

Same two-layer split as Day 3's `alpaca_mcp_server.py` / `alpaca_broker.py`:

- `mcp_server/weather_client.py` — the **adapter** (the `alpaca_broker.py`
  role): owns every HTTP call, all parsing, WMO weather-code → text
  mapping, and raises typed exceptions (`LocationNotFoundError`,
  `WeatherClientError`). No `requests` calls anywhere else. Resilience
  built in: descriptive User-Agent, retry with exponential backoff on
  transient failures (4xx fails fast), and a 10-minute in-process
  geocode cache so repeated questions about the same city don't re-hit
  the geocoder.
- `mcp_server/weather_mcp_server.py` — the **FastMCP server**: thin
  `@mcp.tool` wrappers with Args/Returns docstrings, plus the derived
  prediction/recommendation logic. Every tool returns
  `{"status": "success", ...}` or `{"status": "error", "error_type": ...,
  "message": ...}` — never a stack trace — so the agent can react
  sensibly (e.g. ask the user to clarify a location).
- `mcp_server/app.yaml` / `mcp_server/requirements.txt` — Databricks App
  config, same pattern as Day 3's `mcp_server/`.

## Tools

| Tool | Signature | What it does |
|---|---|---|
| `get_current_weather` | `(location, units="imperial")` | Current temp, feels-like, humidity, precipitation, wind, conditions |
| `get_forecast` | `(location, days=3, units="imperial")` | 1–16 day daily forecast: high/low, rain chance + total, wind |
| `predict_umbrella_needed` | `(location, date)` | **Derived prediction**: umbrella yes/no + confidence + plain-English reasoning |
| `get_travel_recommendation` | `(location, date)` | **Derived recommendation**: packing advice from temp/rain/wind rules (stretch) |
| `compare_weather` | `(locations, days=3, units="imperial")` | Side-by-side forecast for 2–5 cities with per-city stats and objective `coolest_first` / `least_rainy_first` rankings; one bad city doesn't fail the rest (stretch) |

`units` accepts `"imperial"` (default: °F / mph / inches) or `"metric"`
(°C / km/h / mm); response key suffixes follow the choice (`high_f` vs
`high_c`). The two prediction tools stay imperial internally because
their thresholds are defined in °F/inches.

The two prediction tools apply explicit thresholds rather than echoing
the API: umbrella when rain chance > 40% (`RAIN_THRESHOLD_PERCENT`, set
in `app.yaml`) OR forecast total > 0.1 in OR rainy/thunderstorm
conditions; travel advice classifies coat (<45°F high), jacket (<60°F),
heat (>90°F), rain gear (>40% chance), and wind (gusts >30 mph). Each
returns its `reasoning` so the agent can explain the call.

`location` accepts free text — `"Chicago"`, `"Austin, TX"`,
`"Paris, France"` — resolved through Open-Meteo's geocoder, with the
qualifier after the comma used to pick between ambiguous matches (so
`"Springfield, Illinois"` doesn't resolve to Missouri).

## Setup

### 1. Run locally

```bash
cd mcp_server
pip install -r requirements.txt        # needs Python 3.10+ for fastmcp
python weather_mcp_server.py           # serves MCP on :8000
```

No `.env`, no keys. Sanity-check with
[MCP Inspector](https://docs.databricks.com/aws/en/agents/mcp-tools/connect-clients)
against `http://localhost:8000`.

Run the unit tests (no network, no fastmcp needed — works on Python 3.9+):

```bash
python -m unittest discover tests -v
```

They cover geocode disambiguation and caching, the retry/backoff and
User-Agent behavior, date-window validation, WMO code mapping, unit
selection, the umbrella/travel thresholds, and the comparison rankings.

### 2. Deploy as a Databricks App

Same flow as Day 3's step 5 (Git folder + Apps UI, no CLI needed):

1. Create a Git folder in the workspace pointing at this repo.
2. **Compute → Apps → Create app → Custom**, name it e.g. `weather-mcp`,
   point its source at this repo's `mcp_server/` subfolder (so it picks
   up `mcp_server/app.yaml`).
3. Deploy, then copy the app URL.

### 3. Connect the app to the agent

Agent Bricks consumes app-hosted MCP servers **directly** (grant CAN_USE
on the app and pick it in the tool picker) — AI Gateway MCP Services does
not work for `*.databricksapps.com` hosts (blocked by a serverless
network policy on the gateway side). See
[`agent/agent_config.md`](agent/agent_config.md) for the exact
connection steps, the tool list, and evaluation prompts, and
[`agent/system_prompt.md`](agent/system_prompt.md) for the agent's system
prompt (tool-selection rules, error handling, anti-hallucination
guardrails).

## The agent

Agent Bricks' Supervisor Agent API is gated off on trial workspaces
("Supervisor Agent is not available in trial"), so the agent is
implemented as [`agent/weather_agent.py`](agent/weather_agent.py) — the
same loop Agent Bricks runs, built directly on workspace primitives:

- LLM: the `databricks-llama-4-maverick` pay-per-token serving endpoint
  (OpenAI-style tool calling),
- Tools: discovered live from the deployed MCP app via `tools/list` and
  executed via `tools/call` (streamable HTTP),
- System prompt: [`agent/system_prompt.md`](agent/system_prompt.md),
  plus the current date and the exact forecastable date range.

One `databricks auth token` OAuth token authenticates both the serving
endpoint and the Databricks App. Run it:

```bash
cd agent
python weather_agent.py "Will it rain in Chicago tomorrow?"   # one-shot
python weather_agent.py                                        # REPL
```

On a non-trial workspace, the same MCP app plugs straight into Agent
Bricks instead — see [`agent/agent_config.md`](agent/agent_config.md).

## Demonstrating the agent

- [`demo/agent_transcripts.md`](demo/agent_transcripts.md) — **5 real
  agent transcripts** (2026-08-08): umbrella prediction with date
  resolution, packing advice, a Seattle-vs-Denver comparison, the
  unknown-location guardrail, and the beyond-forecast-horizon refusal.
  Tool calls and results are captured unedited.
- [`demo/local_tool_verification.md`](demo/local_tool_verification.md) —
  raw outputs from every tool against the live Open-Meteo API, including
  the umbrella-yes / umbrella-no cases and all three error paths
  (unknown location, malformed date, date beyond the 16-day window).

## Files

```
weather-mcp-agent/
├── README.md                        ← you are here
├── .gitignore
├── mcp_server/
│   ├── weather_mcp_server.py        ← FastMCP server: 5 tools + prediction logic
│   ├── weather_client.py            ← Open-Meteo adapter: all HTTP + parsing
│   ├── app.yaml                     ← Databricks App config (thresholds via env)
│   └── requirements.txt
├── agent/
│   ├── weather_agent.py             ← Llama 4 Maverick + MCP tool-calling agent
│   ├── system_prompt.md             ← agent system prompt
│   └── agent_config.md              ← agent wiring + tool list + eval prompts
├── tests/
│   ├── test_weather_client.py       ← adapter tests (geocode, retry, cache, units, dates)
│   └── test_server_tools.py         ← threshold + comparison-summary tests (fastmcp stubbed)
└── demo/
    ├── agent_transcripts.md         ← 5 real agent Q&A transcripts with tool calls
    └── local_tool_verification.md   ← live-API outputs for every tool + error paths
```
