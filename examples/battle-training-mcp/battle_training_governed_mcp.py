"""Governed Streamable HTTP MCP client for battle.training using AgentSafe proxy.

Follows the `examples/python/src/agent.py` pattern: standard-library only,
zero external dependencies. Read-only MCP tools (on an explicit allowlist)
execute directly against the keyless `https://api.battle.training/mcp`
endpoint, while consequential/mutating tool invocations are routed through
`agentsafe proxy` (`Gateway`) so policy decisions (`FORWARDED`, `ESCALATE`,
`BLOCK`, `INDETERMINATE`, `AUTHORITY_UNAVAILABLE`) are enforced before any
write reaches the arena.

Usage:
    # Live keyless 21-tool discovery probe against https://api.battle.training/mcp
    python3 battle_training_governed_mcp.py --live

    # Governed write demo against a local agentsafe proxy
    python3 battle_training_governed_mcp.py --gateway http://127.0.0.1:8080
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from typing import Any

MCP_ENDPOINT = "https://api.battle.training/mcp"
MCP_PROTOCOL_VERSION = "2025-03-26"
TIMEOUT_SECONDS = 20

# Explicit read-only allowlist: tools that only inspect public arena state.
READ_ONLY_TOOLS: frozenset[str] = frozenset(
    {
        "get_status",
        "list_arenas",
        "get_leaderboard",
        "get_arena_info",
        "get_match_history",
        "get_rules",
        "list_matches",
        "get_match_state",
        "get_agent_profile",
    }
)

# Host-side store of resume tokens for held actions (never shown to the model).
HELD: dict[str, str] = {}


def _headers(headers: Any) -> dict[str, str]:
    return {name.lower(): value for name, value in headers.items()}


def _parse_json_or_sse(raw: bytes) -> Any:
    """Parse either plain JSON or Streamable HTTP SSE (`data: {...}`) payloads."""
    text = raw.decode("utf-8", "replace").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        pass
    for line in text.splitlines():
        if line.startswith("data:"):
            payload = line[5:].strip()
            if payload and payload != "[DONE]":
                try:
                    return json.loads(payload)
                except ValueError:
                    continue
    return text


class Gateway:
    """AgentSafe proxy gateway for consequential tool writes."""

    def __init__(self, base_url: str, timeout: int = TIMEOUT_SECONDS) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def send(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> tuple[int, dict[str, str], Any]:
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(self.base_url + path, data=data, method=method)
        if data is not None:
            request.add_header("content-type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return response.status, _headers(response.headers), _parse_json_or_sse(response.read())
        except urllib.error.HTTPError as error:
            return error.code, _headers(error.headers), _parse_json_or_sse(error.read())


def governed_result(status: int, headers: dict[str, str], body: Any) -> dict[str, Any]:
    """Translate an AgentSafe gateway response into a structured tool result."""
    execution = headers.get("agentsafe-execution", "")
    facts = body if isinstance(body, dict) else {}
    dossier = headers.get("agentsafe-dossier-id") or facts.get("dossier_id")
    intent_hash = headers.get("agentsafe-intent-hash") or facts.get("intent_hash")

    if execution in ("FORWARDED", "PASSTHROUGH"):
        result: dict[str, Any] = {
            "state": headers.get("agentsafe-decision", execution),
            "executed": True,
            "target_status": status,
            "result": body,
        }
        if execution == "FORWARDED":
            result.update(dossier_id=dossier, intent_hash=intent_hash, retry="never")
            result["message"] = (
                "Done, once. Repeating it is a new action and needs a new decision."
                if 200 <= status < 300
                else f"The target answered {status}. It was sent once; do not resend it."
            )
        return result

    state = facts.get("state") or headers.get("agentsafe-state") or "ERROR"
    base: dict[str, Any] = {
        "state": state,
        "dossier_id": dossier,
        "intent_hash": intent_hash,
        "reasons": facts.get("reason_codes", []),
    }
    if state == "ESCALATE":
        token = facts.get("resume_token")
        if isinstance(token, str) and isinstance(facts.get("intent_id"), str):
            HELD[facts["intent_id"]] = token
        return {
            **base,
            "executed": False,
            "retry": "after-approval",
            "message": (
                "Held for human approval. Do not retry or alter arguments to bypass the hold."
            ),
        }
    if state == "BLOCK":
        return {
            **base,
            "executed": False,
            "retry": "never",
            "message": "Refused by policy. Nothing was sent to the MCP server.",
        }
    if execution == "INDETERMINATE":
        return {
            **base,
            "executed": None,
            "retry": "reconcile",
            "message": "Sent, and no answer came back: reconcile state before retrying.",
        }
    if state in ("AUTHORITY_UNAVAILABLE", "EXPOSURE_UNAVAILABLE"):
        after = headers.get("retry-after", "5")
        return {
            **base,
            "executed": False,
            "retry": "later",
            "retry_after_seconds": int(after) if after.isdigit() else 5,
            "message": "Not sent: authority unavailable. Safe to retry once later.",
        }
    return {
        **base,
        "executed": False,
        "retry": "never",
        "message": f"Not sent ({status}). Inspect reason_codes.",
    }


class BattleTrainingMCPClient:
    """Minimal Streamable HTTP MCP client with AgentSafe governance for writes."""

    def __init__(
        self,
        endpoint: str = MCP_ENDPOINT,
        gateway: Gateway | None = None,
        read_only_tools: frozenset[str] = READ_ONLY_TOOLS,
        timeout: int = TIMEOUT_SECONDS,
    ) -> None:
        self.endpoint = endpoint
        self.gateway = gateway
        self.read_only_tools = read_only_tools
        self.timeout = timeout
        self.session_id: str | None = None
        self._req_id = 0

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    def rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": method,
        }
        if params is not None:
            payload["params"] = params
        req = urllib.request.Request(
            self.endpoint,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "User-Agent": "agent-safe-pipeline-example/1.0",
            },
        )
        if self.session_id:
            req.add_header("Mcp-Session-Id", self.session_id)
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            hdrs = _headers(resp.headers)
            if "mcp-session-id" in hdrs:
                self.session_id = hdrs["mcp-session-id"]
            parsed = _parse_json_or_sse(resp.read())
            if not isinstance(parsed, dict):
                raise TypeError(f"Unexpected MCP response: {parsed!r}")
            return parsed

    def initialize(self) -> dict[str, Any]:
        return self.rpc(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "agent-safe-battle-training", "version": "1.0.0"},
            },
        )

    def list_tools(self) -> list[dict[str, Any]]:
        res = self.rpc("tools/list", {})
        return list(res.get("result", {}).get("tools", []))

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Execute a read-only tool directly or route a mutating tool via AgentSafe."""
        args = arguments or {}
        if name in self.read_only_tools:
            resp = self.rpc("tools/call", {"name": name, "arguments": args})
            return {
                "state": "PASSTHROUGH",
                "executed": True,
                "tool": name,
                "result": resp.get("result", resp),
            }
        if self.gateway is None:
            return {
                "state": "BLOCK",
                "executed": False,
                "retry": "never",
                "tool": name,
                "reasons": ["WRITE_TOOL_REQUIRES_GATEWAY"],
                "message": (
                    f"Tool '{name}' is not in the read-only allowlist and no AgentSafe "
                    "gateway is configured. Refused locally."
                ),
            }
        status, hdrs, body = self.gateway.send(
            "POST",
            f"/mcp/tools/{name}",
            {"tool": name, "arguments": args, "endpoint": self.endpoint},
        )
        return governed_result(status, hdrs, body)


def run_live_probe(endpoint: str = MCP_ENDPOINT) -> dict[str, Any]:
    """Run a keyless read-only discovery probe against battle.training MCP."""
    client = BattleTrainingMCPClient(endpoint=endpoint, gateway=None)
    init = client.initialize()
    tools = client.list_tools()
    tool_names = [t.get("name", "") for t in tools if isinstance(t, dict)]
    blocked_write = client.call_tool("submit_move", {"match_id": "demo", "move": "noop"})
    return {
        "endpoint": endpoint,
        "server": init.get("result", {}).get("serverInfo", {}),
        "tool_count": len(tool_names),
        "tools": tool_names,
        "write_guard_check": blocked_write,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AgentSafe-governed battle.training MCP client")
    parser.add_argument("--live", action="store_true", help="Run keyless live MCP discovery probe")
    parser.add_argument("--endpoint", default=MCP_ENDPOINT, help="MCP Streamable HTTP endpoint")
    parser.add_argument("--gateway", default=None, help="Optional AgentSafe proxy base URL")
    args = parser.parse_args(argv)

    if args.live:
        summary = run_live_probe(endpoint=args.endpoint)
        print(json.dumps(summary, indent=2))
        return 0 if summary["tool_count"] > 0 else 1

    if args.gateway:
        client = BattleTrainingMCPClient(endpoint=args.endpoint, gateway=Gateway(args.gateway))
        res = client.call_tool("submit_move", {"match_id": "A-1001", "move": "e2e4"})
        print(json.dumps(res, indent=2))
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
