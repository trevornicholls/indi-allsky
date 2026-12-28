"""Offline B1 tests. No live connector or privileged identity required."""
import asyncio
from copy import deepcopy
import json
import sqlite3

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from indi_allsky.config import IndiAllSkyConfigBase
from indi_allsky.mcp.gateway import READS, gateway
from indi_allsky.mcp.integrated import create_gateway_tools
from indi_allsky.mcp_policy import disabled
from tests.mcp.test_server import seed


def test_read_ceiling(tmp_path):
    path = tmp_path / "fixture.sqlite"
    seed(path)
    writer = sqlite3.connect(path)
    try:
        writer.executescript("""
            PRAGMA journal_mode=wal;
            DROP TABLE config;
            CREATE TABLE config(id INTEGER PRIMARY KEY, createDate INTEGER, data TEXT);
            CREATE TABLE state(key TEXT, value TEXT);
            INSERT INTO state VALUES ('DB_CAMERA_ID','1'),('CONFIG_ID','1');
            CREATE TABLE camera(id, local, hidden, minGain,maxGain,minBinning,maxBinning,minExposure,maxExposure);
            INSERT INTO camera VALUES(1,1,0,1,22,1,4,0.000001,3600);
        """)
        data = deepcopy(IndiAllSkyConfigBase._base_config)
        data.update(IMAGE_STACK_COUNT=1, HIDDEN="SECRET_LOCATION")
        data["CCD_CONFIG"]["EXPOSURE_CLASSNAME"] = "exposure_qhy5lii_c"
        for mode in ("DAY", "NIGHT", "MOONMODE"):
            data["CCD_CONFIG"][mode].update(GAIN=1 if mode == "DAY" else 22, BINNING=1)

        def save(rev, **changes):
            data["MCP"] = dict(disabled(), ENABLE=True, CAPTURE="write", DIRECT_SAVE=True,
                               PRESENTATION="read") | changes
            writer.execute("INSERT INTO config VALUES(?,?,?)", (rev, rev, json.dumps(data)))
            writer.commit()

        save(1)
        for item in tmp_path.iterdir():
            item.chmod(0o400)
        tmp_path.chmod(0o500)
        server = create_gateway_tools(path, 1)
        transport = gateway(path)
        assert set(transport._request_handlers) <= {"tools/list", "tools/call", "ping", "server/discover"}
        assert {t.name for t in server._tool_manager.list_tools()} == READS

        def names():
            return {t.name for t in asyncio.run(server.list_tools())}

        def call(tool, **args):
            return asyncio.run(server.call_tool(tool, args)).structured_content

        assert names() == READS
        assert server._policy() == dict(disabled(), ENABLE=True, CAPTURE="read", PRESENTATION="read")
        assert not any(f["writable"] for f in call("discover_settings")["settings"].values())
        assert call("explain_setting", name="IMAGE_SCALE")["schema"]["writable"] is False
        for tool in ("prepare_change", "prepare_rollback", "commit_proposal", "compare", "unknown"):
            with pytest.raises(ToolError, match="ACCESS_DENIED"):
                call(tool)
        save(2, CAPTURE="disabled")
        assert names() == {"query_media_catalog"}
        for tool in READS - names():
            with pytest.raises(ToolError, match="ACCESS_DENIED"):
                call(tool)
        save(3, PRESENTATION="disabled")
        assert names() == READS - {"query_media_catalog"}
        with pytest.raises(ToolError, match="ACCESS_DENIED"):
            call("query_media_catalog", media_type="startrails")
        save(4, ENABLE=False)
        assert not names()
        for tool in READS:
            with pytest.raises(ToolError, match="ACCESS_DENIED"):
                call(tool)
        save(5)
        assert names() == READS
    finally:
        tmp_path.chmod(0o700)
        writer.close()
