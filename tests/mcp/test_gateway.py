"""Offline B1 tests. No live connector or privileged identity required."""
import asyncio
from copy import deepcopy
import json
import sqlite3

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from indi_allsky.config import IndiAllSkyConfigBase
from indi_allsky.mcp.gateway import gateway
from indi_allsky.mcp.integrated import create_application_server
from indi_allsky.mcp_policy import disabled
from tests.mcp.test_server import seed


READS = {"discover_settings", "read_settings", "explain_setting", "query_image_history",
         "audit_dark_library", "query_media_catalog"}
WRITES = {"prepare_change", "prepare_rollback", "commit_proposal"}


def test_application_permissions(tmp_path):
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

        data["ALLSKYMAP"].update(API_KEY="SECRET", MAP_LATITUDE="SECRET", INTERVAL="SECRET")
        writer.execute("INSERT INTO state VALUES ('GLOBAL_MAP_STATE',?)", (
            json.dumps(dict(registered=True, last_success=100.25, pending="SECRET")),))
        del data["CCD_CONFIG"]["NIGHT"]["GAIN"]
        save(1)
        for item in tmp_path.iterdir():
            item.chmod(0o400)
        tmp_path.chmod(0o500)
        server = create_application_server(path, 1, commit=lambda p: dict(mock=True))
        transport = gateway(path)
        assert set(transport._request_handlers) <= {"tools/list", "tools/call", "ping", "server/discover"}


        def names():
            return {t.name for t in asyncio.run(server.list_tools())}

        def call(tool, **args):
            return asyncio.run(server.call_tool(tool, args)).structured_content

        assert names() == READS | WRITES
        listed = call("discover_settings")["settings"]
        assert "EXPOSURE_PERIOD" in listed and "IMAGE_SCALE" in listed
        assert all(f["area"] == "CAPTURE" for f in listed.values() if f["writable"])
        key = "CCD_CONFIG__NIGHT__GAIN"
        read = call("read_settings", names=[key])
        assert key not in read["saved"]
        assert read["missing_saved"][key]["default"] == 100.0
        field = call("explain_setting", name=key)["schema"]
        assert field["saved_present"] is False and field["default"] == 100.0
        info = call("explain_setting", name="IMAGE_SCALE")
        assert info["schema"]["writable"]
        assert info["wiki_url"] == "https://github.com/aaronwmorris/indi-allsky/wiki/Configuration-Reference"
        assert info["explanation_source"] == "installed Config"
        assert info["explanation"] == "Scale factor for timelapse images."
        assert call("commit_proposal", proposal={})["mock"]
        data["GITHUB_LINK_BASE"] = "https://github.com/trevornicholls"
        save(2, CAPTURE="read")
        moved = call("explain_setting", name="IMAGE_SCALE")
        assert moved["wiki_url"] == info["wiki_url"].replace("aaronwmorris", "trevornicholls")
        for key in ("explanation", "version", "local_note", "entry", "source_sha256"):
            assert moved[key] == info[key]
        assert not moved["schema"]["writable"]
        assert names() == READS
        for tool in WRITES | {"compare", "unknown"}:
            with pytest.raises(ToolError, match="ACCESS_DENIED"):
                call(tool)
        assert not any(f["writable"] for f in call("discover_settings")["settings"].values())
        save(3, CAPTURE="disabled")
        shared = {"discover_settings", "read_settings", "explain_setting"}
        assert names() == shared | {"query_media_catalog"}
        with pytest.raises(ToolError):
            call("read_settings", names=["IMAGE_SCALE"])
        for tool in READS - names():
            with pytest.raises(ToolError, match="ACCESS_DENIED"):
                call(tool)
        save(4, PRESENTATION="disabled")
        assert names() == (READS | WRITES) - {"query_media_catalog"}
        areas = ["ADMIN", "STORAGE", "TELEMETRY", "TRACKING", "SHARING"]
        save(5, **dict.fromkeys(areas, "read"))
        assert names() == READS | WRITES
        for i, area in enumerate(areas):
            tool = "read_" + area.lower() + "_summary"
            save(i+6, AREA_READ_V1=True, CAPTURE="disabled", PRESENTATION="disabled", **{area: "read"})
            assert names() == (shared | ({tool} if area == "SHARING" else set()))
            result = call("discover_settings")
            assert set(result["coverage"]) == {area} and result["coverage"][area]["write"] == 0
            field = next(iter(result["settings"]))
            assert field in call("read_settings", names=[field])["saved"]
            assert call("explain_setting", name=field)["schema"]["area"] == area
            if area == "SHARING":
                summary = call(tool)
                assert "SECRET" not in json.dumps(summary)
                assert summary["allskyteam_map"]["last_success_unix"] == 100.25
                with pytest.raises(ToolError):
                    call("read_settings", names=["ALLSKYMAP__API_KEY"])
            with pytest.raises(ToolError, match="INVALID_ARGUMENTS"):
                call("discover_settings", field="API_KEY")
        save(11, ENABLE=False)
        assert not names()
        for tool in READS | WRITES | {"read_sharing_summary"}:
            with pytest.raises(ToolError, match="ACCESS_DENIED"):
                call(tool)
        save(12)
        assert names() == READS | WRITES
    finally:
        tmp_path.chmod(0o700)
        writer.close()


def test_new_area_consent():
    from indi_allsky.mcp_policy import NEW_READ_AREAS, panel_policy, submission
    old = dict(disabled(), ENABLE=True, **dict.fromkeys(NEW_READ_AREAS, "read"))
    assert panel_policy(old) == dict(disabled(), ENABLE=True)
    new = dict(old, AREA_READ_V1=True)
    assert submission(dict(MCP=new, MCP_REVISION=2), True, 2) == new
    for key in NEW_READ_AREAS:
        with pytest.raises(ValueError):
            submission(dict(MCP=dict(new, **{key: "write"}), MCP_REVISION=2), True, 2)


def test_restricted_selective_rollback(tmp_path):
    """Exercise the real SQLite authorizer with the production rowid alias."""
    from indi_allsky.mcp.proposals import audit_note

    path = tmp_path / "rollback.sqlite"
    writer = sqlite3.connect(path)
    try:
        writer.executescript("""
            PRAGMA journal_mode=wal;
            CREATE TABLE config(id INTEGER PRIMARY KEY, createDate DATETIME NOT NULL,
                                data JSON, note TEXT NOT NULL, user_id INTEGER);
            CREATE TABLE state(key TEXT, value TEXT);
            INSERT INTO state VALUES ('DB_CAMERA_ID','1'),('CONFIG_ID','312');
            CREATE TABLE camera(id,local,hidden,minGain,maxGain,minBinning,maxBinning,minExposure,maxExposure);
            INSERT INTO camera VALUES(1,1,0,1,22,1,4,0.000001,3600);
        """)
        data = deepcopy(IndiAllSkyConfigBase._base_config)
        data["MCP"] = dict(disabled(), ENABLE=True, CAPTURE="write", DIRECT_SAVE=True)
        change = dict(camera_id=1, expected_revision=312, rollback_of=None,
                      diff={"IMAGE_SCALE": {"before": 100, "after": 99}})

        def save(revision, scale, note):
            writer.execute("INSERT INTO config VALUES(?,?,?,?,1)",
                           (revision, revision, json.dumps(dict(data, IMAGE_SCALE=scale)), note))
            writer.commit()

        save(312, 100, "baseline")
        save(313, 99, audit_note(change) + " client=indi-mcp-ro")
        for item in tmp_path.iterdir():
            item.chmod(0o400)
        tmp_path.chmod(0o500)
        server = create_application_server(path, 1)
        args = dict(expected_revision=313, change_revision=313, name="IMAGE_SCALE")
        result = asyncio.run(server.call_tool("prepare_rollback", args)).structured_content
        assert result["rollback_of"] == 313
        assert result["diff"] == {"IMAGE_SCALE": {"before": 99, "after": 100}}
        save(314, 100, "subsequent edit")
        with pytest.raises(ToolError, match="CHANGE_SUPERSEDED"):
            asyncio.run(server.call_tool("prepare_rollback", dict(args, expected_revision=314)))
    finally:
        tmp_path.chmod(0o700)
        writer.close()
