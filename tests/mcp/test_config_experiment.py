"""MCP Phase 2 tests use only isolated fixtures and synthetic secrets."""
import asyncio
from copy import deepcopy
import json
import threading

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import select
from sqlalchemy.orm import Session

from indi_allsky.mcp_policy import disabled
from indi_allsky.config import IndiAllSkyConfigBase
from indi_allsky.mcp.config_experiment import FixtureWorkspace, Revision, create_config_server
from indi_allsky.mcp.setting_schema import FIELDS, Rejected

CANARY = "synthetic-secret-never-return"
RESTRICTED = [
    "ALLSKYMAP", "ALLSKYMAP__API_KEY", "ALLSKYMAP__ALLOW_RESEARCH", "ALLSKYTEAM_MAP__ENABLE",
    "GLOBAL_MAP_ID", "LOCATION_LATITUDE", "LOCATION_LONGITUDE", "ENCRYPT_PASSWORDS",
    "SYNCAPI__APIKEY", "MQTTPUBLISH__PASSWORD", "WEBSOCKET_API_KEY", "LOGIN_DISABLED",
    "ADMIN_NETWORKS", "IMAGE_FOLDER", "INDI_CONFIG_DEFAULTS", "FILETRANSFER__HOST",
    "EXTERNAL_SCRIPT", "DETECT_MASK", "CCD_CONFIG", "CAMERA_INTERFACE", "HIDDEN_FUTURE",
    "IMAGE_SCALE.__class__", "image_scale", "CCD_EXPOSURE_DEF\n", CANARY,
]


@pytest.fixture
def config():
    data = deepcopy(IndiAllSkyConfigBase._base_config)
    data.update(MCP=dict(disabled(), ENABLE=True, CAPTURE="write"), ENCRYPT_PASSWORDS=True, HIDDEN_FUTURE={"unreviewed": CANARY},
                IMAGE_FOLDER="/private/" + CANARY, WEBSOCKET_API_KEY=CANARY)
    data["ALLSKYMAP"].update(API_KEY_E=CANARY, ALLOW_RESEARCH=False)
    return data


@pytest.fixture
def host(config):
    workspace = FixtureWorkspace(config)
    yield workspace
    workspace.close()


@pytest.fixture
def invoke(host):
    server = create_config_server(host)

    def call(tool_name, **args):
        try:
            result = asyncio.run(server.call_tool(tool_name, args))
        except ToolError as exc:
            assert CANARY not in str(exc) and '/private/' not in str(exc)
            assert exc.__context__ is None
            raise
        assert not result.is_error
        assert CANARY not in result.model_dump_json()
        assert '/private/' not in result.model_dump_json()
        return result.structured_content
    return call


def apply(host, invoke, proposal):
    assert host.review() == proposal
    host.approve(proposal)
    return invoke("commit_proposal", expected_revision=proposal["expected_revision"],
                  proposal_id=proposal["proposal_id"])


def test_inventory_and_schema(host, invoke):
    server = create_config_server(host)
    assert {t.name for t in asyncio.run(server.list_tools())} == {
        "read_settings", "discover_settings", "prepare_change", "prepare_rollback", "commit_proposal"}
    assert not asyncio.run(server.list_resources())
    assert not asyncio.run(server.list_prompts())
    with pytest.raises(RuntimeError):
        server.run()
    with pytest.raises(ToolError):
        invoke("approve", approved=True)
    with pytest.raises(ToolError):
        invoke("query_image_history")
    discovery = invoke("discover_settings")
    assert set(discovery["settings"]) == set(FIELDS)
    assert len(FIELDS) == 20
    assert discovery["settings"]["CCD_EXPOSURE_MAX"]["label"] == "Max Exposure"
    assert discovery["settings"]["IMAGE_SCALE"]["type"] == "integer"
    assert {v["value"] for v in discovery["settings"]["DETECT_STARS_METHOD"]["choices"]} == {"template", "sep"}
    assert all(k not in json.dumps(discovery) for k in RESTRICTED)
    assert discovery["coverage"]["pending_review"] > 0


@pytest.mark.parametrize("name", RESTRICTED)
def test_restricted_or_unknown(name, invoke):
    with pytest.raises(ToolError):
        invoke("read_settings", names=["IMAGE_SCALE", name])
    with pytest.raises(ToolError):
        invoke("prepare_change", expected_revision=1, patch={name: CANARY, "IMAGE_SCALE": 83})
    with pytest.raises(ToolError):
        invoke("prepare_rollback", expected_revision=1, change_revision=1, name=name)
    assert invoke("read_settings", names=["IMAGE_SCALE"])["saved"]["revision"] == 1


@pytest.mark.parametrize("patch", [
    {}, {"IMAGE_SCALE": 0}, {"IMAGE_SCALE": 101}, {"IMAGE_SCALE": "10"}, {"IMAGE_SCALE": True},
    {"TARGET_ADU": 256}, {"CLAHE_GRIDSIZE": 3}, {"CLAHE_CLIPLIMIT": -1},
    {"DETECT_STARS_THOLD": 1.1}, {"DETECT_STARS_METHOD": CANARY}, {"IMAGE_FLIP_H": 1},
    {"CCD_EXPOSURE_MAX": 0.0000001}, {"CCD_EXPOSURE_DEF": 16},
    {"CCD_EXPOSURE_MAX": 9, "CCD_EXPOSURE_MIN": 11}, {"CCD_EXPOSURE_MIN_DAY": 16},
    {"CCD_EXPOSURE_MIN": -0.0000001}, {"CCD_EXPOSURE_DEF": float("nan")},
    {"CCD_EXPOSURE_DEF": float("inf")}, {"IMAGE_SCALE": {"secret": CANARY}},
    {"IMAGE_SCALE": 100},
])
def test_validation(invoke, patch):
    with pytest.raises(ToolError):
        invoke("prepare_change", expected_revision=1, patch=patch)


def test_commit_read_rollback_and_hidden_preservation(host, invoke, config):
    patch = {"CCD_EXPOSURE_MAX": 25, "CCD_EXPOSURE_DEF": 18.1234567,
             "IMAGE_SCALE": 80, "DETECT_STARS_METHOD": "sep"}
    proposal = invoke("prepare_change", expected_revision=1, patch=patch)
    assert proposal["diff"]["CCD_EXPOSURE_DEF"] == {"before": 0, "after": 18.123457}
    assert set(proposal["diff"]) == set(patch)
    assert invoke("read_settings", names=list(patch))["saved"]["revision"] == 1
    result = apply(host, invoke, proposal)
    assert result["saved_revision"] == 2 and not result["runtime_applied"]
    next_change = invoke("prepare_change", expected_revision=2, patch={"CLAHE_GRIDSIZE": 12})
    apply(host, invoke, next_change)
    with pytest.raises(ToolError, match="exceeds maximum"):
        invoke("prepare_rollback", expected_revision=3, change_revision=2, name="CCD_EXPOSURE_MAX")
    undo = invoke("prepare_rollback", expected_revision=3, change_revision=2, name="IMAGE_SCALE")
    assert undo["diff"] == {"IMAGE_SCALE": {"before": 80, "after": 100}}
    with pytest.raises(ToolError):
        invoke("commit_proposal", expected_revision=3, proposal_id=undo["proposal_id"])
    assert apply(host, invoke, undo)["saved_revision"] == 4
    with pytest.raises(ToolError):
        invoke("prepare_rollback", expected_revision=4, change_revision=2, name="IMAGE_SCALE")
    read = invoke("read_settings", names=["IMAGE_SCALE", "CLAHE_GRIDSIZE"])
    assert read["saved"] == {"revision": 4, "values": {"IMAGE_SCALE": 100, "CLAHE_GRIDSIZE": 12}}
    assert read["fixture_loaded"] == {"revision": 1, "values": {"IMAGE_SCALE": 100, "CLAHE_GRIDSIZE": 8}}
    assert read["effective_runtime"] is None
    with Session(host._engine) as db:
        rows = db.scalars(select(Revision).order_by(Revision.id)).all()
        assert len(rows) == 4
        assert rows[0].data == config
        for row in rows:
            assert row.encrypted and CANARY not in row.note
            assert {k: v for k, v in row.data.items() if k not in FIELDS} == {
                k: v for k, v in config.items() if k not in FIELDS}
        assert rows[-1].data == dict(config, CCD_EXPOSURE_MAX=25., CCD_EXPOSURE_DEF=18.123457,
                                     DETECT_STARS_METHOD="sep", CLAHE_GRIDSIZE=12)


def test_approval_and_stale_tokens(host, invoke):
    p = invoke("prepare_change", expected_revision=1, patch={"IMAGE_SCALE": 80})
    args = dict(proposal_id=p["proposal_id"], expected_revision=1)
    for extra in ({}, {"approved": True}, {"patch": {"IMAGE_SCALE": 50}}, {"username": "admin"}):
        with pytest.raises(ToolError):
            invoke("commit_proposal", **args, **extra)
    p["diff"]["IMAGE_SCALE"]["after"] = 55
    with pytest.raises(Rejected):
        host.approve(p)
    assert host.review()["diff"]["IMAGE_SCALE"]["after"] == 80
    host.approve(host.review())
    with pytest.raises(ToolError):
        invoke("commit_proposal", proposal_id=args["proposal_id"], expected_revision=2)
    with pytest.raises(ToolError):
        invoke("commit_proposal", proposal_id=CANARY, expected_revision=1)
    p2 = invoke("prepare_change", expected_revision=1, patch={"IMAGE_SCALE": 65})
    with pytest.raises(ToolError):
        invoke("commit_proposal", **args)
    apply(host, invoke, p2)
    with pytest.raises(ToolError):
        invoke("commit_proposal", proposal_id=p2["proposal_id"], expected_revision=1)
    with pytest.raises(ToolError, match="Revision conflict"):
        invoke("prepare_change", expected_revision=1, patch={"IMAGE_SCALE": 70})


def test_concurrent_revision_and_expiry(host, invoke):
    p = invoke("prepare_change", expected_revision=1, patch={"IMAGE_SCALE": 80})
    host.approve(p)
    with Session(host._engine) as db, db.begin():
        db.add(Revision(level='1', note=CANARY, data=db.get(Revision, 1).data, encrypted=True))
    with pytest.raises(ToolError, match="Revision conflict"):
        invoke("commit_proposal", proposal_id=p["proposal_id"], expected_revision=1)
    p = invoke("prepare_change", expected_revision=2, patch={"IMAGE_SCALE": 80})
    host.approve(p)
    host._expires = 0
    with pytest.raises(ToolError):
        invoke("commit_proposal", proposal_id=p["proposal_id"], expected_revision=2)


def test_no_echo_on_invalid_storage(host, invoke):
    with Session(host._engine) as db, db.begin():
        row = db.get(Revision, 1)
        row.data = dict(row.data, TARGET_ADU=CANARY)
    with pytest.raises(ToolError):
        invoke("read_settings", names=["TARGET_ADU"])


def test_all_reviewed_fields_round_trip(host, invoke):
    values = dict(CCD_EXPOSURE_MAX=35., CCD_EXPOSURE_DEF=5.3, CCD_EXPOSURE_MIN=0.01,
                  CCD_EXPOSURE_MIN_DAY=0.0001, TARGET_ADU=80, TARGET_ADU_DAY=90,
                  TARGET_ADU_DEV=11, TARGET_ADU_DEV_DAY=12, NIGHT_CONTRAST_ENHANCE=True,
                  DAYTIME_CONTRAST_ENHANCE=True, CLAHE_CLIPLIMIT=4.2, CLAHE_GRIDSIZE=16,
                  DETECT_STARS=False, DETECT_STARS_METHOD="sep", DETECT_STARS_THOLD=0.42,
                  DETECT_STARS_SEP_THOLD=6., DETECT_STARS_SEP_MAX_RADIUS=23,
                  IMAGE_SCALE=70, IMAGE_FLIP_H=False, IMAGE_FLIP_V=False)
    schema = invoke("discover_settings")["settings"]
    assert set(values) == set(schema)
    assert schema["CCD_EXPOSURE_DEF"]["maximum_field"] == "CCD_EXPOSURE_MAX"
    assert schema["DETECT_STARS_SEP_THOLD"]["used_when"]["DETECT_STARS_METHOD"] == "sep"
    proposal = invoke("prepare_change", expected_revision=1, patch=values)
    assert apply(host, invoke, proposal)["saved_revision"] == 2
    assert invoke("read_settings", names=list(values))["saved"]["values"] == values


def test_one_approval_one_commit_under_contention(host, invoke):
    proposal = invoke("prepare_change", expected_revision=1, patch={"IMAGE_SCALE": 60})
    host.approve(proposal)
    barrier = threading.Barrier(2)
    results = []

    def commit():
        barrier.wait(timeout=5)
        try:
            host.commit(proposal["proposal_id"], 1)
            results.append("saved")
        except Rejected:
            results.append("denied")

    workers = [threading.Thread(target=commit) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=10)
    assert sorted(results) == ["denied", "saved"]
    assert invoke("read_settings", names=["IMAGE_SCALE"])["saved"]["revision"] == 2


def test_invalid_submission_metadata_and_opaque_errors(host, invoke, monkeypatch):
    for rev in (True, None, "1", 1.0):
        with pytest.raises(ToolError):
            invoke("prepare_change", expected_revision=rev, patch={"IMAGE_SCALE": 80})
    with pytest.raises(ToolError):
        invoke("read_settings", names=[{"key": CANARY}])

    def fail(*args, **kwargs):
        raise RuntimeError(CANARY)

    monkeypatch.setattr(host, "read", fail)
    with pytest.raises(ToolError, match="Invalid configuration request"):
        invoke("read_settings", names=["IMAGE_SCALE"])
