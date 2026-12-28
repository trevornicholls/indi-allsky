"""Phase 1 diagnostics. Deliberately independent of Flask and production config."""

import argparse
from datetime import datetime, timezone
import os
import socket
import sys
from pathlib import Path
from typing import Annotated, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from ..mcp_policy import AREAS, direct, permits
from .diagnostics import CameraChanged, Diagnostics, Reconnect

Limit = Annotated[int, Field(strict=True, ge=1, le=100)]
Media = Literal["timelapse", "mini_timelapse", "keogram", "startrails", "startrails_video"]


class DiagnosticServer(MCPServer):
    # The SDK can silently discard extra arguments. Reject them before dispatch.
    allowed = {
        "query_image_history": {"limit"},
        "audit_dark_library": set(),
        "query_media_catalog": {"media_type", "limit"},
    }

    requires_write = frozenset()
    areas = {"query_image_history": "CAPTURE", "audit_dark_library": "CAPTURE",
             "query_media_catalog": "PRESENTATION"}

    def __init__(self, policy_reader):
        super().__init__("indi-allsky-diagnostics")
        self._policy_reader = policy_reader

    def _policy(self):
        try:
            return self._policy_reader() if self._policy_reader else None
        except (Reconnect, CameraChanged):
            raise
        except Exception:
            return None

    def _permitted(self, name, policy):
        if name == "commit_proposal" and not direct(policy):
            return False
        if name not in self.allowed:
            return False
        areas = (self.areas[name],) if self.areas[name] else AREAS
        return any(permits(policy, area, write=name in self.requires_write) for area in areas)

    async def list_tools(self):
        policy = self._policy()
        return [tool for tool in await super().list_tools() if self._permitted(tool.name, policy)]

    async def call_tool(self, name, arguments, context=None):
        snapshot = self._policy()
        if not self._permitted(name, snapshot):
            raise ToolError("ACCESS_DENIED")
        if not isinstance(arguments, dict) or arguments.keys() - self.allowed[name]:
            raise ToolError("INVALID_ARGUMENTS")
        try:
            result = await super().call_tool(name, arguments, context)
        except Exception as error:
            # SDK wraps exceptions. Never return framework or user-supplied strings.
            code = "INVALID_REQUEST"
            for _ in range(6):
                if isinstance(error, (Reconnect, CameraChanged)):
                    code = str(error)
                    break
                if type(error).__name__ == "Rejected":
                    code = {"Permission or revision conflict": "REVISION_CONFLICT",
                            "Camera changed": "CAMERA_CHANGED",
                            "Unsupported setting": "FIELD_DENIED",
                            "Superseded change": "CHANGE_SUPERSEDED"}.get(str(error), "VALIDATION_FAILED")
                    break
                if not error.__cause__:
                    break
                error = error.__cause__
            raise ToolError(code) from None
        # A later revocation must not misreport an already committed transaction.
        if name != "commit_proposal" and (snapshot != self._policy() or not self._permitted(name, snapshot)):
            raise ToolError("ACCESS_DENIED")
        return result

    def run(self, transport="stdio", **options):
        if transport != "stdio" or options:
            raise ValueError("Only local stdio is supported")
        super().run(transport="stdio")


def create_mcp_server(database: Path, camera_id: int, *, policy_reader=None, direct=False, live=False) -> MCPServer:
    """A trusted host supplies current permissions, never the MCP client."""
    reader = Diagnostics(database, camera_id, direct=direct)
    server = DiagnosticServer(policy_reader)

    def response(data, semantics):
        return dict(dataset=("live" if live else "isolated_copy") if direct else "synthetic",
                    source="direct_sqlite" if direct else "static_snapshot",
                    camera_id=camera_id, queried_at_utc=datetime.now(timezone.utc).isoformat(),
                    freshness="new database read" if direct else "snapshot age unknown",
                    timestamp_semantics=semantics, result=data)

    @server.tool()
    def query_image_history(limit: Limit = 20) -> dict[str, object]:
        """Newest first. Exposure in seconds. Image jSQM is relative brightness, never mag/arcsec². Local time has no stored offset."""
        rows = reader.history(limit)
        reply = response(rows, "image.createDate is local wall time without UTC offset. "
                               "INDI processing time. Image jSQM is relative brightness, not calibrated sky magnitude.")
        stamp = rows[0]["timestamp"] if rows else None
        reply["latest_image_local"] = stamp
        reply["latest_image_age_seconds"] = None
        # Only a same-host direct reader can interpret the naive wall clock.
        # Do not guess across a DST fold, clock reversal or malformed date.
        if direct and stamp:
            try:
                local = datetime.fromisoformat(stamp)
                if local.tzinfo is None and local.timestamp() == local.replace(fold=1).timestamp():
                    age = datetime.fromisoformat(reply["queried_at_utc"]).timestamp() - local.timestamp()
                    if age >= 0:
                        reply["latest_image_age_seconds"] = round(age, 1)
            except (ValueError, OverflowError, OSError):
                pass
        return reply

    @server.tool()
    def audit_dark_library() -> dict[str, object]:
        """Dark records for the selected camera. No file or calibration validation."""
        return response(reader.darks(), "Read time only. At most 50 exposure/gain/binning/bit-depth groups. File presence unknown.")

    @server.tool()
    def query_media_catalog(media_type: Media, limit: Limit = 20) -> dict[str, object]:
        """Newest generated records. Success is local generation only."""
        return response(reader.media(media_type, limit),
                        "day_date is the observing date. createDate is local generation record time without offset and can precede file completion. Publication unknown.")

    return server


def _application_guard(event, args):
    if event == "socket.connect":
        from .commit_client import SOCKET
        if args[0].family == socket.AF_UNIX and args[1] == SOCKET:
            return
    _offline(event, args)


def _offline(event, args):
    # Local event loops use socketpair. Never open an IP socket or connect out.
    if event in ("socket.bind", "socket.connect", "socket.getaddrinfo") or (
        event == "socket.__new__" and args[1] in (socket.AF_INET, socket.AF_INET6)
    ):
        raise PermissionError("Network unavailable in diagnostic mode")


def main(*, policy_reader=None):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--transport", choices=["stdio"], default="stdio")
    parser.add_argument("--live-data", action="store_true")
    parser.add_argument("--application", action="store_true", help="Use saved policy and read-only WAL projections")
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--camera-id", required=True, type=int)
    args = parser.parse_args()
    if os.geteuid() == 0:
        parser.error("Use an unprivileged diagnostic account")
    sys.addaudithook(_application_guard if args.application and args.live_data else _offline)
    try:
        if args.application:
            from .integrated import create_application_server
            from .commit_client import commit, compare
            server = create_application_server(args.database, args.camera_id, live=args.live_data,
                                               commit=commit if args.live_data else None,
                                               compare=compare if args.live_data else None)
        else:
            server = create_mcp_server(args.database, args.camera_id, policy_reader=policy_reader)
    except (OSError, ValueError):
        parser.error("Invalid diagnostic database or camera")
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
