"""Typed JSON-RPC 2.0 MCP tool server exposing Coherent-Cluster Stack stages behind Tool Guard."""

from __future__ import annotations

import json
import sys
from typing import Any, Dict

from coherent_cluster_stack.contracts import ToolGuardGate
from coherent_cluster_stack.pipeline import (
    build_j1_qualified_request,
    build_j2_unqualified_request,
    run_stack_pipeline,
)

MCP_TOOLS = [
    {
        "name": "run_coherent_stack_journey",
        "description": "Execute the 10-stage Coherent-Cluster Stack chain for J1 (qualified) or J2 (unqualified refusal) under Tool Guard.",
        "inputSchema": {
            "type": "object",
            "properties": {"journey": {"type": "string", "enum": ["j1", "j2"]}},
            "required": ["journey"],
        },
    }
]


def handle_mcp_request(req: Dict[str, Any]) -> Dict[str, Any]:
    req_id = req.get("id")
    method = req.get("method")
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}
    if method == "tools/call":
        params = req.get("params")
        if not isinstance(params, dict):
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Expected tool parameters"}}
        name = params.get("name")
        args = params.get("arguments")
        if name == "run_coherent_stack_journey":
            j = args.get("journey") if isinstance(args, dict) else None
            if j not in ("j1", "j2"):
                return {"jsonrpc": "2.0", "id": req_id, "error": {
                    "code": -32602, "message": "journey must be 'j1' or 'j2'",
                }}
            payload = build_j1_qualified_request() if j == "j1" else build_j2_unqualified_request()
            report = run_stack_pipeline(payload, gate=ToolGuardGate())
            return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "json", "json": report}]}}
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown tool: {name}"}}
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown method: {method}"}}


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        resp = handle_mcp_request(json.loads(line))
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
