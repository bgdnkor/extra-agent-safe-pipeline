"""Governed Streamable HTTP MCP client example for `agentsafe proxy`.

Demonstrates how a Python agent using `examples/python/src/agent.py`'s
`Gateway` and `governed_result` helpers can govern Streamable HTTP MCP
(`2025-03-26`) tool calls — allowing read-only discovery/queries while
blocking or gating mutating tool invocations before they commit.

Standard library only (Python 3.9+, zero third-party dependencies).

Modes:
    # 1. Offline self-test (local loopback mock AgentSafe + MCP server):
    python3 src/mcp_battle_training.py

    # 2. Route through a running `agentsafe proxy` gateway:
    python3 src/mcp_battle_training.py --gateway http://127.0.0.1:8080

    # 3. Live read-only probe against keyless public battle.training MCP:
    python3 src/mcp_battle_training.py --live
"""

from __future__ import annotations

import argparse
import http.server
import json
import sys
import threading
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from agent import Gateway, governed_result

MCP_PROTOCOL_VERSION = "2025-03-26"
DEFAULT_MCP_URL = "https://api.battle.training/mcp"
TIMEOUT_SECONDS = 20

# Read-only MCP tools safe for keyless discovery/inspection.
READ_ONLY_TOOLS = frozenset({
    "list_ladders",
    "get_ladder",
    "list_matches",
    "get_match",
    "get_leaderboard",
})


def _parse_mcp_payload(raw: bytes, content_type: str) -> Any:
    """Parse either application/json or text/event-stream (SSE) MCP responses."""
    text = raw.decode("utf-8", "replace").strip()
    if not text:
        return None
    if "text/event-stream" in content_type.lower() or text.startswith("event:") or text.startswith("data:"):
        last_obj: Any = None
        for line in text.splitlines():
            if line.startswith("data:"):
                chunk = line[5:].strip()
                if not chunk:
                    continue
                try:
                    last_obj = json.loads(chunk)
                except ValueError:
                    pass
        return last_obj
    try:
        return json.loads(text)
    except ValueError:
        return text


class GovernedMCPClient:
    """Streamable HTTP MCP client that interprets gateway headers via `governed_result`."""

    def __init__(self, endpoint_url: str, *, gateway_mode: bool = False) -> None:
        self.endpoint_url = endpoint_url.rstrip("/")
        self.gateway_mode = gateway_mode
        self.session_id: Optional[str] = None
        self._req_id = 0

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    def _post_rpc(self, payload: Dict[str, Any]) -> Tuple[int, Dict[str, str], Any]:
        data = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id

        req = urllib.request.Request(self.endpoint_url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                if "mcp-session-id" in hdrs:
                    self.session_id = hdrs["mcp-session-id"]
                parsed = _parse_mcp_payload(resp.read(), hdrs.get("content-type", ""))
                return resp.status, hdrs, parsed
        except urllib.error.HTTPError as err:
            hdrs = {k.lower(): v for k, v in err.headers.items()}
            parsed = _parse_mcp_payload(err.read(), hdrs.get("content-type", ""))
            return err.code, hdrs, parsed

    def initialize(self) -> Dict[str, Any]:
        status, hdrs, body = self._post_rpc({
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "agentsafe-python-mcp-demo", "version": "1.0.0"},
            },
        })
        if status >= 400:
            raise RuntimeError(f"MCP initialize failed: HTTP {status}: {body}")
        # Send notifications/initialized (best-effort; 200/202/204 expected)
        self._post_rpc({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        return body if isinstance(body, dict) else {"raw": body}

    def list_tools(self) -> List[Dict[str, Any]]:
        status, _, body = self._post_rpc({
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": "tools/list",
            "params": {},
        })
        if status >= 400 or not isinstance(body, dict):
            raise RuntimeError(f"MCP tools/list failed: HTTP {status}: {body}")
        return list((body.get("result") or {}).get("tools") or [])

    def call_tool(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Invoke an MCP tool, enforcing local read-only policy when not behind a gateway."""
        if not self.gateway_mode and name not in READ_ONLY_TOOLS:
            return governed_result(
                403,
                {"agentsafe-state": "BLOCK", "agentsafe-execution": "BLOCKED"},
                {
                    "state": "BLOCK",
                    "dossier_id": "local-readonly-policy",
                    "reason_codes": ["MUTATING_MCP_TOOL_BLOCKED"],
                },
            )
        status, hdrs, body = self._post_rpc({
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        })
        if "agentsafe-execution" in hdrs or "agentsafe-state" in hdrs:
            return governed_result(status, hdrs, body)
        return {
            "state": "ALLOW" if 200 <= status < 300 else "ERROR",
            "executed": 200 <= status < 300,
            "target_status": status,
            "result": body,
        }


def _start_mock_server() -> Tuple[http.server.ThreadingHTTPServer, str]:
    """Start a loopback mock AgentSafe + Streamable HTTP MCP server for offline testing."""
    tools = [
        {"name": "list_ladders", "description": "List active tactical ladders (read-only)."},
        {"name": "create_bot", "description": "Create a new arena bot (mutating write)."},
    ]

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            req = json.loads(raw.decode("utf-8"))
            method = req.get("method")
            req_id = req.get("id")

            if method == "initialize":
                self._send_json(200, {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "serverInfo": {"name": "mock-battle-training", "version": "1.0.0"},
                        "capabilities": {"tools": {}},
                    },
                }, {"Mcp-Session-Id": "mock-session-1", "agentsafe-execution": "PASSTHROUGH"})
            elif method == "notifications/initialized":
                self.send_response(202)
                self.end_headers()
            elif method == "tools/list":
                self._send_json(200, {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"tools": tools},
                }, {"agentsafe-execution": "PASSTHROUGH"})
            elif method == "tools/call":
                tname = (req.get("params") or {}).get("name", "")
                if tname in READ_ONLY_TOOLS:
                    self._send_json(200, {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"content": [{"type": "text", "text": json.dumps([{"id": "tactical-1"}])}]},
                    }, {"agentsafe-execution": "PASSTHROUGH", "agentsafe-decision": "ALLOW"})
                else:
                    self._send_json(403, {
                        "state": "BLOCK",
                        "dossier_id": "dos-mock-mcp-block",
                        "intent_hash": "sha256:mock-create-bot",
                        "reason_codes": ["POLICY_BLOCK_MUTATING_TOOL"],
                    }, {"agentsafe-state": "BLOCK", "agentsafe-execution": "BLOCKED"})
            else:
                self._send_json(400, {"error": f"unknown method {method}"}, {})

        def _send_json(self, code: int, payload: Dict[str, Any], extra_headers: Dict[str, str]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            for k, v in extra_headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}/mcp"


def run_demo(endpoint_url: str, *, gateway_mode: bool) -> Dict[str, Any]:
    client = GovernedMCPClient(endpoint_url, gateway_mode=gateway_mode)
    init = client.initialize()
    tools = client.list_tools()
    read_res = client.call_tool("list_ladders", {})
    write_res = client.call_tool("create_bot", {"name": "unauthorized-demo-bot"})

    assert read_res["executed"] is True, f"Expected read tool to execute: {read_res}"
    assert write_res["executed"] is False and write_res["state"] == "BLOCK", (
        f"Expected mutating tool to be blocked: {write_res}"
    )
    assert write_res["retry"] == "never", f"Expected retry=never on BLOCK: {write_res}"

    return {
        "endpoint": endpoint_url,
        "gateway_mode": gateway_mode,
        "server_info": (init.get("result") or {}).get("serverInfo"),
        "tools_discovered": len(tools),
        "read_call": {"tool": "list_ladders", "executed": read_res["executed"], "state": read_res["state"]},
        "write_call": {
            "tool": "create_bot",
            "executed": write_res["executed"],
            "state": write_res["state"],
            "retry": write_res["retry"],
            "dossier_id": write_res.get("dossier_id"),
        },
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Governed Streamable HTTP MCP demo for agentsafe proxy.")
    parser.add_argument("--live", action="store_true", help=f"Probe live keyless MCP endpoint ({DEFAULT_MCP_URL}).")
    parser.add_argument("--gateway", type=str, default="", help="Route MCP calls through an agentsafe proxy URL.")
    args = parser.parse_args(argv)

    if args.gateway:
        # Touch Gateway from agent.py to keep the shared base_url contract consistent
        gw = Gateway(args.gateway)
        summary = run_demo(gw.base_url + "/mcp", gateway_mode=True)
    elif args.live:
        summary = run_demo(DEFAULT_MCP_URL, gateway_mode=False)
    else:
        server, url = _start_mock_server()
        try:
            summary = run_demo(url, gateway_mode=True)
        finally:
            server.shutdown()
            server.server_close()

    print(json.dumps(summary, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
