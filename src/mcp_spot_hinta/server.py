"""Minimal MCP server over stdio, implemented with the standard library.

Why hand-rolled instead of the official ``mcp`` SDK?  This server needs
exactly four JSON-RPC methods (``initialize``, ``ping``, ``tools/list``,
``tools/call``) over newline-delimited stdio.  Implementing that directly
keeps the install at *zero dependencies*: no SDK, no pydantic, no version
skew, nothing to audit beyond this file — ``pip install`` (or even a bare
checkout with ``PYTHONPATH=src``) is all a user needs.  The protocol
surface used here is stable across MCP revisions 2024-11-05 to 2025-11-25,
and version negotiation below echoes the client's version when supported.

Framing: one JSON object per line on stdin/stdout.  Nothing except MCP
messages may be written to stdout; diagnostics go to stderr.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Optional, TextIO

from . import __version__
from .prices import Config, PriceDataError, PriceService
from .tools import (
    TOOL_DEFINITIONS,
    ToolArgumentError,
    ToolExecutionError,
    Tools,
    dispatch,
)

SUPPORTED_PROTOCOL_VERSIONS = (
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
LATEST_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]

INSTRUCTIONS = (
    "Finnish spot electricity prices (region FI by default) with all-in "
    "prices in c/kWh including margin, grid transfer and electricity tax. "
    "Use get_current_price for 'now', get_cheapest_hours to schedule "
    "flexible loads, get_price_schedule for a whole day, and "
    "should_i_run_now to decide whether an appliance should run now or "
    "wait. Tomorrow's prices are published around 14:00 Europe/Helsinki."
)


def _result(request_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


class MCPServer:
    """Transport-independent message handler (easy to unit-test)."""

    def __init__(self, tools: Tools) -> None:
        self.tools = tools
        self.protocol_version: Optional[str] = None

    def handle(self, message: Any) -> Optional[dict[str, Any]]:
        """Handle one decoded JSON-RPC message; None means 'no reply'."""
        if not isinstance(message, dict):
            return _error(None, -32600, "Invalid Request: expected a JSON object.")
        method = message.get("method")
        request_id = message.get("id")
        is_notification = "id" not in message
        params = message.get("params") or {}
        if not isinstance(params, dict):
            params = {}

        if is_notification:
            # notifications/initialized, notifications/cancelled, ... :
            # notifications never get a response.
            return None
        if not isinstance(method, str):
            return _error(request_id, -32600, "Invalid Request: missing method.")

        if method == "initialize":
            requested = params.get("protocolVersion")
            self.protocol_version = (
                requested
                if requested in SUPPORTED_PROTOCOL_VERSIONS
                else LATEST_PROTOCOL_VERSION
            )
            return _result(
                request_id,
                {
                    "protocolVersion": self.protocol_version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {
                        "name": "mcp-spot-hinta",
                        "title": "Finnish spot electricity prices",
                        "version": __version__,
                    },
                    "instructions": INSTRUCTIONS,
                },
            )
        if method == "ping":
            return _result(request_id, {})
        if method == "tools/list":
            return _result(request_id, {"tools": TOOL_DEFINITIONS})
        if method == "tools/call":
            return self._call_tool(request_id, params)
        return _error(request_id, -32601, f"Method not found: {method}")

    def _call_tool(self, request_id: Any, params: dict) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str):
            return _error(request_id, -32602, "Invalid params: 'name' is required.")
        try:
            data = dispatch(self.tools, name, params.get("arguments"))
        except ToolArgumentError as exc:
            return _error(request_id, -32602, str(exc))
        except ToolExecutionError as exc:
            return _result(
                request_id,
                {
                    "content": [{"type": "text", "text": str(exc)}],
                    "isError": True,
                },
            )
        return _result(
            request_id,
            {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(data, indent=2, ensure_ascii=False),
                    }
                ],
                "structuredContent": data,
                "isError": False,
            },
        )

    def serve(self, stdin: TextIO, stdout: TextIO) -> int:
        for line in stdin:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                response: Optional[dict[str, Any]] = _error(
                    None, -32700, "Parse error: invalid JSON."
                )
            else:
                try:
                    response = self.handle(message)
                except Exception as exc:  # never let one message kill the server
                    print(f"mcp-spot-hinta: internal error: {exc!r}", file=sys.stderr)
                    request_id = message.get("id") if isinstance(message, dict) else None
                    response = (
                        _error(request_id, -32603, f"Internal error: {exc}")
                        if request_id is not None
                        else None
                    )
            if response is not None:
                stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
                stdout.flush()
        return 0


def build_server(config: Optional[Config] = None) -> MCPServer:
    config = config or Config.from_env()
    return MCPServer(Tools(PriceService(config=config)))


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mcp-spot-hinta",
        description=(
            "MCP server exposing Finnish spot electricity prices "
            "(api.spot-hinta.fi) to AI assistants over stdio. "
            "With no flags it speaks MCP on stdin/stdout."
        ),
    )
    parser.add_argument(
        "--version", action="version", version=f"mcp-spot-hinta {__version__}"
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="fetch the current price once, print it, and exit (smoke test)",
    )
    parser.add_argument(
        "--tools",
        action="store_true",
        help="print the MCP tool definitions as JSON and exit",
    )
    args = parser.parse_args(argv)

    if args.tools:
        print(json.dumps(TOOL_DEFINITIONS, indent=2, ensure_ascii=False))
        return 0
    try:
        server = build_server()
    except PriceDataError as exc:
        print(f"mcp-spot-hinta: configuration error: {exc}", file=sys.stderr)
        return 2
    if args.check:
        try:
            data = server.tools.get_current_price({})
        except ToolExecutionError as exc:
            print(f"mcp-spot-hinta: {exc}", file=sys.stderr)
            return 1
        print(data["summary"])
        return 0
    return server.serve(sys.stdin, sys.stdout)


if __name__ == "__main__":
    raise SystemExit(main())
