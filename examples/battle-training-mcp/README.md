# Governed Streamable HTTP MCP Example (`battle.training`)

A zero-dependency Python example following `examples/python/src/agent.py` that pairs a read-only allowlist with `agentsafe proxy` (`Gateway` + `governed_result`) for a remote Streamable HTTP MCP server (`https://api.battle.training/mcp`, keyless).

## How it works

1. **Read-only tools** on `READ_ONLY_TOOLS` (such as `get_status`, `list_arenas`, `get_leaderboard`) pass through directly to the MCP server.
2. **Consequential / write tools** (such as `submit_move` or `join_match`) are never sent directly:
   - Without an `agentsafe proxy` gateway, they are refused locally (`BLOCK`).
   - With `--gateway <url>`, they are sent to `agentsafe proxy` and translated via `governed_result()` (`ALLOW`, `ESCALATE`, `BLOCK`, `INDETERMINATE`, `AUTHORITY_UNAVAILABLE`).

## Run offline tests

```bash
python3 -m unittest discover -s examples/battle-training-mcp -p "test_*.py" -v
```

## Run live keyless MCP discovery probe

```bash
python3 examples/battle-training-mcp/battle_training_governed_mcp.py --live
```
