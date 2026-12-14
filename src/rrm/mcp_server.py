"""Minimal zero-dependency JSON-RPC 2.0 stdio MCP server for rrm memory tools."""

from __future__ import annotations

import json
import sys
from typing import Any, TextIO

from . import __version__
from .tools import MemoryToolRegistry


def handle_mcp_request(request: dict[str, Any], registry: MemoryToolRegistry) -> dict[str, Any] | None:
    method = request.get("method", "")
    req_id = request.get("id")
    params = request.get("params") or {}

    if method == "notifications/initialized":
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "request-review-memory", "version": __version__},
            },
        }

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"tools": registry.mcp_schemas()},
        }

    if method == "tools/call":
        tool_name = str(params.get("name", ""))
        args = params.get("arguments") or {}
        outcome = registry.execute(tool_name, args)
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(outcome, indent=2),
                    }
                ],
                "isError": not outcome.get("ok", False),
            },
        }

    if req_id is None:
        return None

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def serve_stdio(
    registry: MemoryToolRegistry,
    in_stream: TextIO | None = None,
    out_stream: TextIO | None = None,
) -> None:
    inp = in_stream or sys.stdin
    out = out_stream or sys.stdout
    for line in inp:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            out.write(json.dumps(resp) + "\n")
            out.flush()
            continue
        resp = handle_mcp_request(req, registry)
        if resp is not None:
            out.write(json.dumps(resp) + "\n")
            out.flush()
