"""Phase 1 diagnostics. Deliberately independent of Flask and production config."""

import argparse
import os
import socket
import sys
from pathlib import Path
from typing import Annotated, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .diagnostics import Diagnostics

Limit = Annotated[int, Field(strict=True, ge=1, le=100)]
Media = Literal["timelapse", "mini_timelapse", "keogram", "startrails", "startrails_video"]


class DiagnosticServer(MCPServer):
    # The SDK can silently discard extra arguments. Reject them before dispatch.
    allowed = {
        "query_image_history": {"limit"},
        "audit_dark_library": set(),
        "query_media_catalog": {"media_type", "limit"},
    }

    async def call_tool(self, name, arguments, context=None):
        if name not in self.allowed:
            raise ToolError("Unknown diagnostic tool")
        if not isinstance(arguments, dict) or arguments.keys() - self.allowed[name]:
            raise ToolError("Unsupported diagnostic arguments")
        return await super().call_tool(name, arguments, context)

    def run(self, transport="stdio", **options):
        if transport != "stdio" or options:
            raise ValueError("Only local stdio is supported")
        super().run(transport="stdio")


def create_mcp_server(database: Path, camera_id: int) -> MCPServer:
    """The three registrations below are the entire server-side allowlist."""
    reader = Diagnostics(database, camera_id)
    server = DiagnosticServer("indi-allsky-diagnostics")

    @server.tool()
    def query_image_history(limit: Limit = 20) -> list[dict]:
        """Newest captures first. Timestamp is stored createDate, exposure in seconds."""
        return reader.history(limit)

    @server.tool()
    def audit_dark_library() -> dict[str, int]:
        """Count all and active dark records for the selected camera."""
        return reader.darks()

    @server.tool()
    def query_media_catalog(media_type: Media, limit: Limit = 20) -> list[dict]:
        """Newest generated product records. Success is local generation only."""
        return reader.media(media_type, limit)

    return server


def _offline(event, args):
    # Local event loops use socketpair. Never open an IP socket or connect out.
    if event in ("socket.bind", "socket.connect", "socket.getaddrinfo") or (
        event == "socket.__new__" and args[1] in (socket.AF_INET, socket.AF_INET6)
    ):
        raise PermissionError("Network unavailable in diagnostic mode")


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--transport", choices=["stdio"], default="stdio")
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--camera-id", required=True, type=int)
    args = parser.parse_args()
    if os.geteuid() == 0:
        parser.error("Use an unprivileged diagnostic account")
    sys.addaudithook(_offline)
    try:
        server = create_mcp_server(args.database, args.camera_id)
    except (OSError, ValueError):
        parser.error("Invalid diagnostic database or camera")
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
