"""Private SQLite and synthetic camera. No deployed services or actual workers."""
from copy import deepcopy
from unittest.mock import Mock

import pytest

from indi_allsky.config import IndiAllSkyConfig, db
from indi_allsky.flask import mcp_commit as host
from indi_allsky.flask.models import (IndiAllSkyDbTaskQueueTable as Task, TaskQueueQueue,
                                      TaskQueueState, IndiAllSkyDbStateTable as State)
from indi_allsky.mcp.proposals import CaptureSettings
from tests.mcp.test_capture_schema import encrypted
from tests.mcp.test_native_fields import fixture, Revision


@pytest.fixture(autouse=True)
def tasks(fixture, monkeypatch):
    monkeypatch.setattr(host.syslog, "syslog", Mock())
    Task.__table__.create(db.engine)
    yield
    db.session.rollback()
    Task.__table__.drop(db.engine)


def settings():
    return CaptureSettings(db.session.connection().connection.driver_connection, 1,
                           restricted=True, write=True, compare=host._other_pending)


def prepare(scale=99):
    return settings().prepare(Revision.query.count(), {"IMAGE_SCALE": scale}, reload=True)


def approved(proposal):
    return dict(proposal, reload_approval=proposal["reload"]["approval"])


def worker():
    from indi_allsky.allsky import IndiAllSky
    from indi_allsky.flask.miscDb import miscDb
    obj = IndiAllSky.__new__(IndiAllSky)
    obj._config_obj = IndiAllSkyConfig()
    obj.config = obj._config_obj.config
    obj._miscDb = miscDb(obj.config)
    obj._reload = False
    obj._mcp_reload_id = None
    return obj


def test_save_only_unchanged():
    proposal = settings().prepare(1, {"IMAGE_SCALE": 99})
    assert "reload" not in proposal
    result = host._save(proposal)
    assert result["saved_revision"] == 2 and result["runtime_applied"] is False
    assert Task.query.count() == 0


def test_native_reload_and_audit():
    daemon = worker()
    proposal = prepare()
    assert proposal["reload"]["pending"] == {}
    result = host._save(approved(proposal), "indi-mcp-ro")
    assert result["save_status"] == "saved" and result["reload_status"] == "pending"
    assert result["saved_revision"] == 2 and result["loaded_revision_marker"] == 1
    assert result["runtime_applied"] is None
    task = Task.query.one()
    assert task.queue == TaskQueueQueue.MAIN and task.data["action"] == "reload"
    assert task.data["client"] == "indi-mcp-ro" and "client=indi-mcp-ro" in db.session.get(Revision, 2).note
    daemon._queueManualTasks()
    assert daemon._mcp_reload_id == task.id
    db.session.rollback()
    daemon._runMcpReload(daemon._mcp_reload_id)
    assert task.state == TaskQueueState.SUCCESS
    assert daemon.config["IMAGE_SCALE"] == 99
    assert settings().read(["IMAGE_SCALE"])["loaded_revision_marker"] == 2
    assert settings().prepare(2, {"IMAGE_SCALE": None}, undo=2)["diff"]["IMAGE_SCALE"]["after"] == 100


def test_stale_or_altered():
    proposal = prepare()
    for key in ("diff", "advice", "reload"):
        changed = approved(deepcopy(proposal))
        changed[key]["extra"] = True
        assert "error" in host._save(changed)
    for invalid in (proposal, dict(proposal, reload_approval="bad"), {"reload": True}, approved(proposal) | {"action":"restart"}):
        assert "error" in host._save(invalid)
    db.session.get(State, "CONFIG_ID").value = "98"
    db.session.commit()
    assert "error" in host._save(approved(proposal))
    assert Revision.query.count() == 1 and Task.query.count() == 0


def test_pending_visible_and_bound():
    assert host._save(settings().prepare(1, {"IMAGE_FLIP_H": False}))["saved_revision"] == 2
    proposal = prepare()
    assert proposal["reload"]["pending"] == {"IMAGE_FLIP_H": {"loaded": True, "saved": False}}
    changed = approved(deepcopy(proposal))
    changed["reload"]["pending"].clear()
    assert "error" in host._save(changed)
    assert host._save(approved(proposal))["reload_status"] == "pending"


def test_hidden_scope_or_missing_marker():
    from indi_allsky.mcp.config_experiment import _revision
    data = deepcopy(Revision.query.one().data)
    data["HIDDEN_FUTURE"] = "private_string"
    db.session.add(_revision(data, "fixture", True))
    db.session.commit()
    for marker in ("1", "45"):
        db.session.get(State, "CONFIG_ID").value = marker
        db.session.commit()
        proposal = prepare()
        assert not proposal["reload"]["available"]
        assert "HIDDEN_FUTURE" not in str(proposal) and "private_string" not in str(proposal)
        assert "error" in host._save(dict(proposal, reload_approval="bad"))
    assert Task.query.count() == 0 and Revision.query.count() == 2


def test_save_failure(monkeypatch):
    monkeypatch.setattr(host.GuardedConfig, "save", Mock(side_effect=ValueError))
    assert "error" in host._save(approved(prepare()))
    assert Task.query.count() == 0 and Revision.query.count() == 1


@pytest.mark.parametrize("phase", ["before", "after", "dispatch"])
def test_revocation(phase, monkeypatch):
    daemon = worker()
    proposal = approved(prepare())
    def revoke():
        row = db.session.get(Revision, Revision.query.count())
        row.data = dict(row.data, MCP=dict(row.data["MCP"], CAPTURE="read"))
        db.session.commit()
    if phase == "before":
        revoke()
        assert "error" in host._save(proposal)
        assert Task.query.count() == 0
    elif phase == "after":
        original = host._queue_reload
        def between(*args):
            revoke()
            return original(*args)
        monkeypatch.setattr(host, "_queue_reload", between)
        result = host._save(proposal)
        assert result["saved_revision"] == 2 and result["reload_status"] == "failed"
        assert Task.query.count() == 0
    else:
        host._save(proposal)
        daemon._queueManualTasks()
        revoke()
        daemon._runMcpReload(daemon._mcp_reload_id)
        assert Task.query.one().state == TaskQueueState.FAILED
        assert daemon.config["IMAGE_SCALE"] == 100
    assert not settings().writable("IMAGE_SCALE")


def test_unknown_ack_no_retry(monkeypatch):
    proposal = approved(prepare())
    commit = db.session.commit
    def timeout():
        queued = Task.query.count()
        commit()
        if queued:
            raise TimeoutError
    monkeypatch.setattr(db.session, "commit", timeout)
    result = host._save(proposal)
    assert result["saved_revision"] == 2 and result["reload_status"] == "unknown"
    assert host._save(proposal)["error"] == "REVISION_CONFLICT"
    assert Task.query.count() == 1 and Revision.query.count() == 2


def test_mismatched_loaded_result_never_succeeds(monkeypatch):
    daemon = worker()
    result = host._save(approved(prepare()))
    daemon._queueManualTasks()
    db.session.rollback()
    monkeypatch.setattr(daemon._miscDb, "getState", lambda key: "3")
    daemon._runMcpReload(daemon._mcp_reload_id)
    assert result["reload_status"] == "pending"
    assert Task.query.one().state == TaskQueueState.FAILED
    assert Revision.query.count() == 2


def test_newer_save_before_dispatch():
    daemon = worker()
    host._save(approved(prepare()))
    daemon._queueManualTasks()
    assert host._save(settings().prepare(2, {"IMAGE_SCALE": 98}))["saved_revision"] == 3
    daemon._runMcpReload(daemon._mcp_reload_id)
    assert Task.query.one().state == TaskQueueState.FAILED
    assert settings().read(["IMAGE_SCALE"])["loaded_revision_marker"] == 1


def test_pending_read_only_requires_owner():
    from indi_allsky.mcp.config_experiment import _revision
    data = deepcopy(Revision.query.one().data)
    data["LOCATION_NAME"] = "Example"
    data["MCP"]["ADMIN"] = "read"
    assert settings().describe()["settings"]["LOCATION_NAME"]["area"] == "ADMIN"
    db.session.add(_revision(data, "fixture", True))
    db.session.commit()
    proposal = prepare()
    assert proposal["reload"]["pending"]["LOCATION_NAME"]["saved"] == "Example"
    assert not proposal["reload"]["available"]
    assert "approval" not in proposal["reload"]


def test_sdk_contract(monkeypatch, tmp_path):
    import asyncio
    from contextlib import nullcontext
    from indi_allsky.mcp.integrated import SettingsReader, create_application_server
    from mcp.server.mcpserver.exceptions import ToolError
    monkeypatch.setattr(SettingsReader, "__init__", lambda *a, **kw: None)
    monkeypatch.setattr(SettingsReader, "transaction", lambda self: nullcontext(
        db.session.connection().connection.driver_connection))
    path = tmp_path / "test.sqlite"
    path.touch()
    from indi_allsky.mcp.diagnostics import Diagnostics
    monkeypatch.setattr(Diagnostics, "__init__", lambda *a, **kw: None)
    server = create_application_server(path, 1, commit=host._save, compare=host._other_pending)

    async def exercise():
        fields = settings().describe()
        args = dict(expected_revision=1, patch={"IMAGE_SCALE": 99})
        with pytest.raises(ToolError):
            await server.call_tool("prepare_change", dict(args, reload="true"))
        p = (await server.call_tool("prepare_change", dict(args, reload=True))).structured_content
        assert p["reload"]["available"]
        assert (await server.call_tool("commit_proposal", dict(proposal=p))).structured_content["error"]
        r = await server.call_tool("commit_proposal", dict(proposal=p, reload_approval=p["reload"]["approval"]))
        assert r.structured_content["reload_status"] == "pending"
        assert settings().describe()["settings"] == fields["settings"]
    asyncio.run(exercise())


def test_read_only_capture_cannot_restart_other_areas():
    row = Revision.query.one()
    row.data = dict(row.data, MCP=dict(row.data["MCP"], CAPTURE="read"))
    db.session.commit()
    view = settings()
    assert view.writable("LOCATION_NAME")
    p = view.prepare(1, {"LOCATION_NAME": "Example"}, reload=True)
    assert not p["reload"]["available"]
    assert "error" in host._save(dict(p, reload_approval="forged"))
    assert Task.query.count() == 0


def test_socket_result_and_uncertainty():
    import io
    import json
    from indi_allsky.mcp.commit_client import exchange
    proposal = approved(prepare())
    result = host._save(proposal)
    sock = Mock()
    sock.makefile.return_value = io.BytesIO(json.dumps(result).encode())
    response = exchange(sock, proposal)
    assert response["reload_status"] == "pending" and response["loaded_revision_marker"] == 1
    sock.makefile.side_effect = TimeoutError
    assert exchange(sock, proposal) == {"error": "CHECK_SAVED_REVISION"}
    assert sock.sendall.call_count == 2
