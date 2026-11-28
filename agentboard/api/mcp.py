"""Auto-generated stdio MCP server derived directly from `agentboard.api.commands.COMMANDS`."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, TextIO

from agentboard import _sanity
from agentboard.core import db

from .commands import COMMAND_BY_MCP, ArgSpec, CommandSpec, dispatch_command, mcp_commands

PROTOCOL_VERSION = "2024-11-05"


def _arg_schema(arg: ArgSpec) -> dict[str, Any]:
    if arg.kind == "int":
        prop: dict[str, Any] = {"type": "integer"}
    elif arg.kind == "float":
        prop = {"type": "number"}
    elif arg.kind == "bool":
        prop = {"type": "boolean"}
    elif arg.kind == "list":
        prop = {"type": "array", "items": {"type": "string"}}
    else:
        prop = {"type": "string"}
    if arg.choices:
        prop["enum"] = list(arg.choices)
    if arg.help:
        prop["description"] = arg.help
    if arg.default is not None:
        prop["default"] = arg.default
    return prop


def command_to_mcp_tool(cmd: CommandSpec) -> dict[str, Any]:
    """Build an MCP tool definition + JSON Schema directly from a CommandSpec."""
    properties: dict[str, Any] = {}
    required: list[str] = []
    for arg in cmd.args:
        properties[arg.name] = _arg_schema(arg)
        if arg.required:
            required.append(arg.name)
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = required
    return {
        "name": cmd.mcp_name,
        "description": f"[{cmd.name}] {cmd.summary}",
        "inputSchema": schema,
    }


def mcp_tools() -> list[dict[str, Any]]:
    """Return all auto-generated MCP tools from `COMMANDS`."""
    return [command_to_mcp_tool(c) for c in mcp_commands()]


def handle_jsonrpc_message(
    msg: dict[str, Any],
    *,
    home: Path | str | None = None,
    actor: str = "mcp",
) -> dict[str, Any] | None:
    """Process one JSON-RPC 2.0 MCP request and return a response dict (or None for notifications)."""
    req_id = msg.get("id")
    method = msg.get("method", "")
    params = msg.get("params") or {}

    if req_id is None and method.startswith("notifications/"):
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "agentboard", "version": _sanity.version_string()},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": mcp_tools()}}

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        if tool_name not in COMMAND_BY_MCP:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": f"unknown tool: {tool_name!r}"},
            }
        spec = COMMAND_BY_MCP[tool_name]
        try:
            out = dispatch_command(
                spec.name,
                arguments,
                home=home,
                actor=actor,
                project=arguments.get("project"),
                json_mode=True,
            )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(out, default=str)}],
                    "structuredContent": out if isinstance(out, dict) else {"result": out},
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"error": str(exc)})}],
                    "isError": True,
                },
            }

    if req_id is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"method not found: {method!r}"},
    }


def serve_stdio(
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    *,
    home: Path | str | None = None,
    actor: str = "mcp",
) -> int:
    """Run newline-delimited JSON-RPC 2.0 MCP server over stdio."""
    in_stream = stdin or sys.stdin
    out_stream = stdout or sys.stdout
    for raw_line in in_stream:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            err = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"parse error: {exc}"},
            }
            out_stream.write(json.dumps(err) + "\n")
            out_stream.flush()
            continue
        resp = handle_jsonrpc_message(msg, home=home, actor=actor)
        if resp is not None:
            out_stream.write(json.dumps(resp, default=str) + "\n")
            out_stream.flush()
    return 0
