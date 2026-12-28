"""Dedicated Dell gateway stdio process. No application commit or compare client."""
import json
import logging
import os
from pathlib import Path
import sys

import anyio
import mcp_types as types
from mcp.server.lowlevel.server import Server
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.stdio import stdio_server
from mcp.shared.exceptions import MCPError

from .diagnostics import Reconnect
from .integrated import create_gateway_tools
from .server import _offline

READS = frozenset({"discover_settings", "read_settings", "explain_setting",
                   "query_image_history", "audit_dark_library", "query_media_catalog"})
RECONNECT = "RECONNECT_REQUIRED"


def gateway(database, *, live=False):
    tools = create_gateway_tools(database, 1, live=live)
    if tools.allowed.keys() != READS or tools.requires_write:
        raise RuntimeError("Unexpected inventory")

    async def listing(ctx, params):
        # DiagnosticServer intersects each listing and both sides of each
        # invocation with fresh policy. Never use an inventory as authority.
        try:
            return types.ListToolsResult(tools=[t for t in await tools.list_tools() if t.name in READS])
        except Reconnect:
            raise MCPError(-32001, RECONNECT) from None

    async def call(ctx, params):
        code = "ACCESS_DENIED"
        if params.name in READS:
            try:
                return await tools.call_tool(params.name, params.arguments or {})
            except ToolError as exc:
                code = str(exc) if str(exc) in {
                    RECONNECT, "CAMERA_CHANGED", "ACCESS_DENIED", "INVALID_ARGUMENTS",
                    "FIELD_DENIED", "VALIDATION_FAILED",
                } else "INVALID_REQUEST"
        return types.CallToolResult(is_error=True, content=[types.TextContent(type="text", text=code)])

    # The high-level SDK registers prompts, resources and subscriptions even
    # when empty. Only this low-level instance is connected to the transport.
    return Server("indi-mcp-readonly", version="1", on_list_tools=listing, on_call_tool=call)


class _Output:
    """Redact SDK protocol errors and end this one-shot process on inode turnover."""
    def __init__(self, stream):
        self.stream = stream
        self.close_after_flush = False

    async def write(self, line):
        msg = json.loads(line)
        if "error" in msg:
            self.close_after_flush = msg["error"]["message"] == RECONNECT
            msg["error"] = {"code": msg["error"]["code"],
                            "message": RECONNECT if self.close_after_flush else "INVALID_REQUEST"}
            line = json.dumps(msg) + "\n"
        result = msg.get("result", {})
        if result.get("isError") and result.get("content", [{}])[0].get("text") == RECONNECT:
            self.close_after_flush = True
        await self.stream.write(line)

    async def flush(self):
        await self.stream.flush()
        if self.close_after_flush:
            # A blocked stdin read cannot wait for the peer to close first.
            os._exit(0)


def main(database):
    if os.geteuid() == 0:
        raise SystemExit(126)
    logging.disable(logging.CRITICAL)
    sys.addaudithook(_offline)
    server = gateway(Path(database), live=True)

    async def serve():
        wire = os.fdopen(os.dup(1), "w", encoding="utf-8")
        os.dup2(2, 1)  # launcher sends stray prints and diagnostics to /dev/null
        async with stdio_server(stdout=_Output(anyio.wrap_file(wire))) as (reader, writer):
            await server.run(reader, writer, server.create_initialization_options())

    anyio.run(serve)
