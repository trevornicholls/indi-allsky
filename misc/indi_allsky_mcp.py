#!/usr/bin/env python3
"""INDI Allsky Model Context Protocol (MCP) Server CLI launcher."""

import sys
from pathlib import Path

# Ensure package root is in sys.path
sys.path.insert(0, str(Path(__file__).parent.parent.absolute()))

from indi_allsky.mcp.server import main


if __name__ == "__main__":
    main()
