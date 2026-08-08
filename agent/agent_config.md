# Agent Bricks configuration — Weather Prediction Agent

## Connecting the MCP server to the agent

Agent Bricks connects to MCP servers hosted as **Databricks Apps
directly** — do *not* register the app through AI Gateway → MCP Services.
(We verified the hard way: the gateway's serverless fetcher refuses
`*.databricksapps.com` destinations — "denied because of serverless
network policy" — regardless of the account egress policy. MCP Services
is for third-party/external servers only.)

1. Deploy `mcp_server/` as a Databricks App (see the project README).
   Deployed: `https://weather-mcp-7474652845909285.aws.databricksapps.com`
   (MCP endpoint at `/mcp`, no trailing slash).
2. Make sure agent users have **CAN_USE** permission on the `weather-mcp`
   app (Compute → Apps → weather-mcp → Permissions).
3. In the Agent Bricks tool picker, choose the **MCP server / Databricks
   App** source and select the `weather-mcp` app — Databricks introspects
   it and lists the 5 tools below. (In the Supervisor Agent API this is
   `create-tool` with tool type `app`.)

## Agent

- Type: **Custom LLM** (single tool-calling agent; no supervisor needed)
- System prompt: [`system_prompt.md`](system_prompt.md)
- Tools: all 5 from the `weather-prediction` MCP server

| Tool | Signature | Purpose |
|---|---|---|
| `get_current_weather` | `(location)` | Current temp, feels-like, humidity, wind, conditions |
| `get_forecast` | `(location, days=3)` | Daily high/low, rain chance/total, wind for 1–16 days |
| `predict_umbrella_needed` | `(location, date)` | Derived yes/no + confidence + reasoning (40% chance / 0.1 in / rainy-conditions thresholds) |
| `get_travel_recommendation` | `(location, date)` | Derived packing advice (coat <45°F high, jacket <60°F, heat >90°F, rain gear >40%, wind gusts >30 mph) |
| `compare_weather` | `(locations, days=3)` | Side-by-side multi-city forecast (2–5 cities) |

## Evaluation prompts

Use these in Agent Bricks' evaluate step before enabling live chat:

- "Will it rain in Chicago tomorrow?"
- "Should I bring a jacket to Austin this weekend?"
- "I'm choosing between Seattle and Denver for a trip next week — which has better weather?"
- "What's the weather in Xxqzzyblorp?" (should ask for clarification, not hallucinate)
- "What will the weather be in Paris on Christmas?" (beyond 16 days — should decline, not guess)
