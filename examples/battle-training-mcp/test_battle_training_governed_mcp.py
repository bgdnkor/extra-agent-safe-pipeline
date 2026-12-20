"""Offline unit tests for the AgentSafe-governed battle.training MCP example."""

from __future__ import annotations

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import battle_training_governed_mcp as mod


class _MockMCPHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        method = body.get("method")
        req_id = body.get("id")
        if method == "initialize":
            resp = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": mod.MCP_PROTOCOL_VERSION,
                    "serverInfo": {"name": "battle-training-mock", "version": "1.0.0"},
                },
            }
        elif method == "tools/list":
            resp = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "tools": [
                        {"name": "get_status", "description": "Read arena status"},
                        {"name": "submit_move", "description": "Submit a match move"},
                    ]
                },
            }
        elif method == "tools/call":
            resp = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": "ok"}]},
            }
        else:
            resp = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "unknown"}}

        payload = f"event: message\ndata: {json.dumps(resp)}\n\n".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Mcp-Session-Id", "sess-test-1")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class _MockGatewayHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        tool = body.get("tool")
        if tool == "submit_move":
            out = json.dumps(
                {
                    "state": "ESCALATE",
                    "intent_id": "int_123",
                    "resume_token": "tok_secret_123",
                    "dossier_id": "dos_123",
                    "reason_codes": ["HIGH_IMPACT_MOVE"],
                }
            ).encode("utf-8")
            self.send_response(202)
            self.send_header("Content-Type", "application/json")
            self.send_header("AgentSafe-State", "ESCALATE")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
        else:
            out = json.dumps({"ok": True}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("AgentSafe-Execution", "FORWARDED")
            self.send_header("AgentSafe-Decision", "ALLOW")
            self.send_header("AgentSafe-Dossier-Id", "dos_ok")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)


class TestGovernedBattleTrainingMCP(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mcp_server = HTTPServer(("127.0.0.1", 0), _MockMCPHandler)
        cls.mcp_port = cls.mcp_server.server_address[1]
        cls.mcp_thread = threading.Thread(target=cls.mcp_server.serve_forever, daemon=True)
        cls.mcp_thread.start()

        cls.gw_server = HTTPServer(("127.0.0.1", 0), _MockGatewayHandler)
        cls.gw_port = cls.gw_server.server_address[1]
        cls.gw_thread = threading.Thread(target=cls.gw_server.serve_forever, daemon=True)
        cls.gw_thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.mcp_server.shutdown()
        cls.mcp_server.server_close()
        cls.gw_server.shutdown()
        cls.gw_server.server_close()

    def test_read_only_passthrough_and_local_write_block(self) -> None:
        client = mod.BattleTrainingMCPClient(endpoint=f"http://127.0.0.1:{self.mcp_port}/mcp")
        init = client.initialize()
        self.assertEqual(init["result"]["serverInfo"]["name"], "battle-training-mock")
        self.assertEqual(client.session_id, "sess-test-1")

        tools = client.list_tools()
        self.assertEqual([t["name"] for t in tools], ["get_status", "submit_move"])

        read_res = client.call_tool("get_status")
        self.assertTrue(read_res["executed"])
        self.assertEqual(read_res["state"], "PASSTHROUGH")

        write_res = client.call_tool("submit_move", {"move": "e2e4"})
        self.assertFalse(write_res["executed"])
        self.assertEqual(write_res["state"], "BLOCK")
        self.assertIn("WRITE_TOOL_REQUIRES_GATEWAY", write_res["reasons"])

    def test_write_routed_through_agentsafe_gateway(self) -> None:
        mod.HELD.clear()
        gw = mod.Gateway(f"http://127.0.0.1:{self.gw_port}")
        client = mod.BattleTrainingMCPClient(
            endpoint=f"http://127.0.0.1:{self.mcp_port}/mcp",
            gateway=gw,
        )
        esc = client.call_tool("submit_move", {"move": "e2e4"})
        self.assertFalse(esc["executed"])
        self.assertEqual(esc["state"], "ESCALATE")
        self.assertEqual(esc["retry"], "after-approval")
        self.assertEqual(mod.HELD.get("int_123"), "tok_secret_123")

        fwd = client.call_tool("join_match", {"arena": "standard"})
        self.assertTrue(fwd["executed"])
        self.assertEqual(fwd["state"], "ALLOW")
        self.assertEqual(fwd["dossier_id"], "dos_ok")


if __name__ == "__main__":
    unittest.main()
