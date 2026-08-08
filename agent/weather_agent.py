"""
Weather agent: Llama 4 Maverick (Databricks FMAPI) + the deployed
weather-prediction MCP server.

Agent Bricks' Supervisor Agent API is unavailable on trial workspaces, so
this script implements the same loop those products run: it discovers the
MCP server's tools over streamable HTTP, exposes them to
databricks-llama-4-maverick as OpenAI-style function specs through the
workspace serving endpoint, executes the model's tool calls against the
MCP server, and repeats until the model produces a final answer.

Auth: one OAuth token from `databricks auth token` works for both the
serving endpoint and the Databricks App hosting the MCP server. No
secrets are stored anywhere.

Usage:
    python weather_agent.py "Will it rain in Chicago tomorrow?"
    python weather_agent.py            # interactive REPL
"""

import datetime
import json
import pathlib
import subprocess
import sys

import requests

WORKSPACE = "https://dbc-08add949-9c19.cloud.databricks.com"
MODEL_ENDPOINT = f"{WORKSPACE}/serving-endpoints/databricks-llama-4-maverick/invocations"
MCP_URL = "https://weather-mcp-7474652845909285.aws.databricksapps.com/mcp"
SYSTEM_PROMPT_FILE = pathlib.Path(__file__).with_name("system_prompt.md")
MAX_TOOL_ROUNDS = 6


def _databricks_token() -> str:
    out = subprocess.run(
        ["databricks", "auth", "token"], capture_output=True, text=True, check=True
    )
    return json.loads(out.stdout)["access_token"]


def _parse_sse_json(text: str) -> dict:
    """Extract the JSON-RPC payload from a streamable-HTTP (SSE) response."""
    for line in text.splitlines():
        if line.startswith("data:"):
            return json.loads(line[len("data:"):].strip())
    return json.loads(text)  # plain JSON responses


class MCPClient:
    """Minimal streamable-HTTP MCP client (initialize / tools/list / tools/call)."""

    def __init__(self, url: str, token: str):
        self.url = url
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        self._id = 0
        self._handshake()

    def _post(self, payload: dict) -> dict:
        r = requests.post(self.url, headers=self.headers, json=payload, timeout=60)
        r.raise_for_status()
        return _parse_sse_json(r.text) if r.text.strip() else {}

    def _call(self, method: str, params=None) -> dict:
        self._id += 1
        payload = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            payload["params"] = params
        resp = self._post(payload)
        if "error" in resp:
            raise RuntimeError(f"MCP error from {method}: {resp['error']}")
        return resp.get("result", {})

    def _handshake(self):
        self._id += 1
        r = requests.post(
            self.url,
            headers=self.headers,
            json={
                "jsonrpc": "2.0",
                "id": self._id,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "weather-agent", "version": "1.0"},
                },
            },
            timeout=60,
        )
        r.raise_for_status()
        self.headers["mcp-session-id"] = r.headers.get("mcp-session-id", "")
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def list_tools(self) -> list:
        return self._call("tools/list").get("tools", [])

    def call_tool(self, name: str, arguments: dict) -> str:
        result = self._call("tools/call", {"name": name, "arguments": arguments})
        parts = []
        for item in result.get("content", []):
            if item.get("type") == "text":
                parts.append(item["text"])
        return "\n".join(parts) or json.dumps(result)


def _mcp_tools_to_openai(tools: list) -> list:
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t.get("inputSchema", {"type": "object", "properties": {}}),
            },
        }
        for t in tools
    ]


def _load_system_prompt() -> str:
    text = SYSTEM_PROMPT_FILE.read_text(encoding="utf-8")
    prompt = text.split("\n---\n", 1)[1].strip() if "\n---\n" in text else text
    today = datetime.date.today()
    horizon = today + datetime.timedelta(days=15)
    return (
        f"{prompt}\n\nToday's date is {today.isoformat()} ({today.strftime('%A')}). "
        f"Resolve all relative dates against it. Forecasts exist ONLY for dates "
        f"from {today.isoformat()} through {horizon.isoformat()}. If the user asks "
        f"about any date outside that range, do NOT call any tool - reply in plain "
        f"prose that forecasts are limited to 16 days ahead."
    )


def ask(question: str, mcp: MCPClient, token: str, verbose: bool = True) -> str:
    """Run one question through the model <-> MCP tool-calling loop."""
    tools = _mcp_tools_to_openai(mcp.list_tools())
    messages = [
        {"role": "system", "content": _load_system_prompt()},
        {"role": "user", "content": question},
    ]
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    for _ in range(MAX_TOOL_ROUNDS):
        r = requests.post(
            MODEL_ENDPOINT,
            headers=headers,
            json={"messages": messages, "tools": tools, "max_tokens": 1000, "temperature": 0},
            timeout=120,
        )
        r.raise_for_status()
        msg = r.json()["choices"][0]["message"]
        tool_calls = msg.get("tool_calls")
        if not tool_calls:
            return msg.get("content", "")

        messages.append(msg)
        for call in tool_calls:
            fn = call["function"]
            args = json.loads(fn["arguments"] or "{}")
            if verbose:
                print(f"  [tool call] {fn['name']}({json.dumps(args)})")
            try:
                result = mcp.call_tool(fn["name"], args)
            except Exception as exc:
                result = json.dumps({"status": "error", "message": str(exc)})
            if verbose:
                print(f"  [tool result] {result[:300]}{'...' if len(result) > 300 else ''}")
            messages.append(
                {"role": "tool", "tool_call_id": call.get("id", fn["name"]), "content": result}
            )
    return "Stopped: exceeded maximum tool-calling rounds."


def main():
    token = _databricks_token()
    mcp = MCPClient(MCP_URL, token)
    print(f"Connected to {MCP_URL} - tools: {[t['name'] for t in mcp.list_tools()]}\n")

    if len(sys.argv) > 1:
        question = " ".join(sys.argv[1:])
        print(f"Q: {question}")
        print(f"A: {ask(question, mcp, token)}")
        return

    while True:
        try:
            question = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if question.lower() in ("exit", "quit", ""):
            break
        print(f"agent> {ask(question, mcp, token)}\n")


if __name__ == "__main__":
    main()
