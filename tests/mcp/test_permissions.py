"""Policy tests run on synthetic revisions and diagnostic fixtures only."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from indi_allsky import mcp_policy as policy
from indi_allsky.config import IndiAllSkyConfigBase, app
from indi_allsky.mcp.config_experiment import FixtureWorkspace, create_config_server, _revision
from indi_allsky.mcp.server import create_mcp_server
from .test_server import seed


def names(server):
    return {t.name for t in asyncio.run(server.list_tools())}


def call(server, tool, **args):
    return asyncio.run(server.call_tool(tool, args)).structured_content


def test_admin_render_and_submission():
    user = SimpleNamespace(is_authenticated=True, is_admin=True, is_active=True)
    assert policy.admin(user, False) and not policy.admin(user, True)
    for attr in vars(user):
        assert not policy.admin(SimpleNamespace(**{**vars(user), attr: False}), False)
    defaults = IndiAllSkyConfigBase._base_config["MCP"]
    assert defaults == policy.disabled() and len(policy.AREAS) == 7
    with app.test_request_context():
        template = app.jinja_env.get_template("config/mcp.html")
        html = template.render(mcp_policy=defaults, mcp_areas=policy.AREAS, mcp_levels=policy.LEVELS)
        assert html.count('role="radiogroup"') == 7 and html.count('value="disabled" checked') == 7
        assert "/ajax/mcp-review" not in html
        assert 'id="mcp-enable" checked' not in html
        direct = dict(defaults, ENABLE=True, CAPTURE="write", DIRECT_SAVE=True)
        assert policy.direct(direct) and not policy.direct(dict(direct, DIRECT_SAVE="yes"))
        panel = template.render(mcp_policy=direct, mcp_areas=policy.AREAS, mcp_levels=policy.LEVELS)
        assert "mcp-direct" not in panel and "mcp-password" not in panel
        app.jinja_env.get_template("config.html")
    assert policy.submission({}, False, 1) is None
    data = dict(MCP=dict(defaults, ENABLE=True, CAPTURE="read"), MCP_REVISION=1)
    assert policy.submission(data, True, 1) == data["MCP"]
    with pytest.raises(PermissionError):
        policy.submission(data, False, 1)
    with pytest.raises(ValueError):
        policy.submission(data, True, 2)


@pytest.mark.parametrize("bad", [None, {}, [], {"ENABLE": True},
    dict(policy.disabled(), ENABLE=1), dict(policy.disabled(), ENABLE=True, STORAGE="admin"),
    dict(policy.disabled(), ENABLE=True, CAPTURE="read", EXTRA="write")])
def test_malformed_fails_closed(bad):
    assert not policy.permits(bad, "CAPTURE")
    with pytest.raises(ValueError):
        policy.submission(dict(MCP=bad, MCP_REVISION=1), True, 1)


def test_policy_boundary(tmp_path):
    snap = tmp_path / "synthetic.sqlite"
    seed(snap)
    base = deepcopy(IndiAllSkyConfigBase._base_config)
    host = FixtureWorkspace(base)
    config = create_config_server(host)
    diag = create_mcp_server(snap, 1, policy_reader=host.policy)
    assert not names(create_mcp_server(snap, 1))
    assert not names(diag) and not names(config)

    def save(enabled=True, **areas):
        with host._session() as session:
            data = dict(base, MCP=dict(policy.disabled(), ENABLE=enabled, **areas))
            session.add(_revision(data, "Admin fixture", False))
            session.commit()

    save(False, CAPTURE="write", PRESENTATION="read")
    assert not names(diag) and not names(config)
    save(PRESENTATION="write", ADMIN="write", STORAGE="write", TELEMETRY="write",
         SHARING="write", TRACKING="write")
    assert names(diag) == {"query_media_catalog"} and not names(config)
    with pytest.raises(ToolError):
        call(diag, "query_image_history")
    with pytest.raises(ToolError):
        call(config, "read_settings", names=["IMAGE_SCALE"])
    save(CAPTURE="read")
    assert names(diag) == {"query_image_history", "audit_dark_library"}
    assert names(config) == {"discover_settings", "read_settings"}
    assert not any(x["writable"] for x in call(config, "discover_settings")["settings"].values())
    assert call(config, "read_settings", names=["IMAGE_SCALE"])["saved"]["revision"] == 4
    with pytest.raises(ToolError):
        call(config, "prepare_change", expected_revision=4, patch={"IMAGE_SCALE": 85})
    save(CAPTURE="write", PRESENTATION="write")
    assert len(names(config)) == 5 and len(names(diag)) == 3
    for key in ("MCP", "MCP__ENABLE", "MCP.CAPTURE", "MCP_REVISION", "ALLSKYMAP__API_KEY"):
        with pytest.raises(ToolError):
            call(config, "read_settings", names=[key])
        with pytest.raises(ToolError):
            call(config, "prepare_change", expected_revision=5, patch={key: True})
    p = call(config, "prepare_change", expected_revision=5, patch={"IMAGE_SCALE": 85})
    args = dict(expected_revision=5, proposal_id=p["proposal_id"])
    with pytest.raises(ToolError):
        call(config, "commit_proposal", **args)
    host.approve(host.review())
    save(CAPTURE="read")
    with pytest.raises(ToolError):
        call(config, "commit_proposal", **args)
    assert call(config, "read_settings", names=["IMAGE_SCALE"])["saved"]["revision"] == 6
    host.close()


def test_native_policy_projection_and_revocation(tmp_path):
    from indi_allsky.config import IndiAllSkyConfig, db
    from indi_allsky.mcp.config_experiment import Revision, User

    snap = tmp_path / "fixture.sqlite"
    seed(snap)
    with app.app_context():
        assert db.engine.url.database == ":memory:"
        tables = [User.__table__, Revision.__table__]
        for table in tables:
            table.create(db.engine)
        try:
            data = deepcopy(IndiAllSkyConfigBase._base_config)
            data.pop("MCP")
            db.session.add(User(id=1, username="admin", email="admin@example.invalid", password="!"))
            db.session.add(_revision(data, "Legacy fixture", False))
            db.session.commit()
            server = create_mcp_server(snap, 1, policy_reader=lambda: policy.saved_policy(db.session))
            assert not names(server)
            # A generic config save must not install a policy, even with an admin name.
            cfg = IndiAllSkyConfig()
            cfg.config["MCP"] = dict(policy.disabled(), ENABLE=True, PRESENTATION="read")
            cfg.save("admin", "Untrusted import")
            assert not names(server)
            with pytest.raises(ToolError):
                call(server, "query_media_catalog", media_type="keogram")
        finally:
            db.session.remove()
            for table in reversed(tables):
                table.drop(db.engine)


def test_restricted_application_session(tmp_path):
    import json
    import sqlite3
    from indi_allsky.mcp.integrated import create_application_server

    path = tmp_path / "app.sqlite"
    seed(path)
    writer = sqlite3.connect(path)
    try:
        assert writer.execute("pragma journal_mode=wal").fetchone()[0] == "wal"
        writer.executescript("""
            DROP TABLE config;
            CREATE TABLE config(id INTEGER PRIMARY KEY, createDate INTEGER, data TEXT);
            CREATE TABLE state(key TEXT, value TEXT);
            INSERT INTO state VALUES ('DB_CAMERA_ID','1'),('CONFIG_ID','1');
            CREATE TABLE camera(id, local, hidden, minGain,maxGain,minBinning,maxBinning,minExposure,maxExposure);
            INSERT INTO camera VALUES(1,1,0,1,22,1,4,0.000001,3600);
        """)
        data = deepcopy(IndiAllSkyConfigBase._base_config)
        data.update(IMAGE_STACK_COUNT=1, HIDDEN="SECRET_FIXTURE")
        data["CCD_CONFIG"]["EXPOSURE_CLASSNAME"] = "exposure_qhy5lii_c"
        for mode in ("DAY", "NIGHT", "MOONMODE"):
            data["CCD_CONFIG"][mode].update(GAIN=1 if mode == "DAY" else 22, BINNING=1)

        def save(revision, **permissions):
            data["MCP"] = dict(policy.disabled(), **permissions)
            writer.execute("INSERT INTO config VALUES(?,?,?)", (revision, revision, json.dumps(data)))
            writer.commit()

        save(1)
        for item in tmp_path.iterdir():
            item.chmod(0o400)
        tmp_path.chmod(0o500)
        calls = []
        server = create_application_server(path, 1, commit=lambda p: calls.append(p) or {"ok": True})
        assert not names(server)
        save(2, ENABLE=True, CAPTURE="write")
        assert "EXPOSURE_PERIOD" in call(server, "discover_settings")["settings"]
        args = dict(expected_revision=2, patch={"IMAGE_SCALE": 80})
        assert "prepare_change" not in names(server)
        assert not any(f["writable"] for f in call(server, "discover_settings")["settings"].values())
        with pytest.raises(ToolError, match="ACCESS_DENIED"):
            call(server, "prepare_change", **args)
        assert "commit_proposal" not in names(server)
        with pytest.raises(ToolError):
            call(server, "read_settings", names=["HIDDEN"])
        assert call(server, "audit_dark_library")["dataset"] == "isolated_copy"
        save(3, ENABLE=True, CAPTURE="read")
        assert "explain_setting" in names(server)
        info = call(server, "explain_setting", name="CCD_CONFIG__DAY__GAIN")
        assert info["reference_only"] and info["schema"]["writable"] is False
        assert "SECRET_FIXTURE" not in str(info)
        for key in ("HIDDEN", "MCP", "../../config.py", "IMAGE_SCALE" * 100):
            with pytest.raises(ToolError, match="FIELD_DENIED"):
                call(server, "explain_setting", name=key)
        assert "prepare_change" not in names(server)
        with pytest.raises(ToolError):
            call(server, "prepare_change", expected_revision=3, patch=args["patch"])
        assert call(server, "read_settings", names=["IMAGE_SCALE"])["saved_revision"] == 3
        writer.execute("update state set value='2' where key='DB_CAMERA_ID'")
        writer.commit()
        with pytest.raises(ToolError, match="CAMERA_CHANGED"):
            call(server, "audit_dark_library")
        writer.execute("update state set value='1' where key='DB_CAMERA_ID'")
        writer.commit()
        save(4, ENABLE=True, CAPTURE="write", DIRECT_SAVE=True)
        with pytest.raises(ToolError, match="REVISION_CONFLICT"):
            call(server, "prepare_change", expected_revision=1, patch=args["patch"])
        preview = call(server, "prepare_change", expected_revision=4, patch=args["patch"])
        assert set(preview["diff"]) == {"IMAGE_SCALE"}
        assert "CANNOT_COMPARE" in {w["code"] for w in preview["advice"]["warnings"]}
        assert "SECRET_FIXTURE" not in str(preview)
        assert "commit_proposal" in names(server)
        assert call(server, "commit_proposal", proposal={"test": 1}) == {"ok": True}
        save(5, ENABLE=True, CAPTURE="write")
        assert "commit_proposal" not in names(server)
        with pytest.raises(ToolError, match="ACCESS_DENIED"):
            call(server, "commit_proposal", proposal={"test": 2})
        assert calls == [{"test": 1}]
        save(6, CAPTURE="write")
        with pytest.raises(ToolError, match="ACCESS_DENIED"):
            call(server, "explain_setting", name="IMAGE_SCALE")
        assert not names(server)
        with pytest.raises(ToolError):
            call(server, "read_settings", names=["IMAGE_SCALE"])
        # Close all users of the old WAL first. Reserve old inodes by
        # opening a second pair of placeholder files after SQLite closes.
        tmp_path.chmod(0o700)
        path.chmod(0o600)
        writer.close()
        for i in range(8):
            (tmp_path / f"reserve-{i}").touch()
        writer = sqlite3.connect(path)
        save(7, ENABLE=True, PRESENTATION="read")
        for item in tmp_path.iterdir():
            item.chmod(0o400)
        tmp_path.chmod(0o500)
        with pytest.raises(ToolError, match="RECONNECT_REQUIRED"):
            names(server)
        assert names(create_application_server(path, 1)) == {"query_media_catalog", "discover_settings", "read_settings", "explain_setting"}
    finally:
        tmp_path.chmod(0o700)
        writer.close()


def test_commit_rejects_other_peer(monkeypatch):
    import json
    import socket
    from indi_allsky.flask import mcp_commit

    monkeypatch.setattr(mcp_commit.pwd, "getpwnam", lambda _: SimpleNamespace(pw_uid=-1))
    monkeypatch.setattr(mcp_commit, "_save", lambda _: pytest.fail("unauthenticated commit"))
    client, peer = socket.socketpair()
    with client, peer:
        mcp_commit.handle(peer)
        assert json.loads(client.recv(512)) == {"error": "ACCESS_DENIED"}


def test_grants_require_explicit_direct_mode():
    old = dict(policy.disabled(), ENABLE=True, CAPTURE="write")

    def submit(current, **change):
        return policy.submission(dict(MCP=dict(current, **change), MCP_REVISION=1), True, 1)

    old = policy.panel_policy(old)
    assert old["CAPTURE"] == "read" and not policy.direct(submit(old, PRESENTATION="read"))
    assert not policy.direct(submit(submit(old, ENABLE=False), ENABLE=True))
    granted = submit(old, CAPTURE="write", DIRECT_SAVE=True)
    assert policy.direct(submit(granted, PRESENTATION="read"))
    assert policy.direct(submit(submit(granted, ENABLE=False), ENABLE=True))
    assert not policy.direct(submit(policy.panel_policy(dict(granted, CAPTURE="read"))))
    for change in (dict(CAPTURE="write"), dict(PRESENTATION="write"), dict(ADMIN="read"),
                   dict(DIRECT_SAVE=True), dict(STORAGE="write")):
        with pytest.raises(ValueError):
            submit(policy.disabled(), **change)


def test_local_advice_reply():
    import json
    import socket
    from indi_allsky.mcp.advice import MESSAGES
    from indi_allsky.mcp.commit_client import exchange
    from indi_allsky.mcp.setting_schema import CAPTURE_FIELDS

    reply = dict(saved_revision=4, runtime_applied=False, reload_required=True,
                 loaded_revision_marker=1, comparison="compared", pending_settings=list(CAPTURE_FIELDS),
                 other_pending=True, advice_changed=True,
                 warnings=[dict(code=k, message=v) for k, v in MESSAGES.items()])
    client, peer = socket.socketpair()
    with client, peer:
        peer.sendall(json.dumps(dict(reply, extra="hidden")).encode())
        peer.shutdown(socket.SHUT_WR)
        assert exchange(client, {}) == reply

def test_dormant_grants():
    stored = dict.fromkeys(policy.AREAS, "write")
    stored.update(ENABLE=True, DIRECT_SAVE=True)
    assert policy.direct(stored)
    assert policy.permits(stored, "PRESENTATION")
    assert not policy.permits(stored, "PRESENTATION", write=True)
    for key in policy.AREAS.keys() - {"CAPTURE", "PRESENTATION"}:
        for level in ("read", "write"):
            stored[key] = level
            assert not policy.permits(stored, key)
            assert not policy.permits(stored, key, write=True)
            assert policy.panel_policy(stored)[key] == "disabled"
    assert policy.panel_policy(stored)["PRESENTATION"] == "read"


def test_comparison_wire_is_boolean_only(monkeypatch):
    import socket
    import json
    from indi_allsky.flask import mcp_commit
    from indi_allsky.mcp.commit_client import exchange, commit
    request = {"compare_revision": 9, "loaded_revision": 7}
    assert commit(request) == {"error": "INVALID_REQUEST"}
    monkeypatch.setattr(mcp_commit.pwd, "getpwnam", lambda _: SimpleNamespace(pw_uid=65534))
    monkeypatch.setattr(mcp_commit, "_save", lambda _: pytest.fail("unexpected save"))
    monkeypatch.setattr(mcp_commit, "_preview", lambda arg: arg == request)
    client, peer = socket.socketpair()
    with client, peer:
        client.sendall(json.dumps(request).encode())
        client.shutdown(socket.SHUT_WR)
        mcp_commit.handle(peer)
        assert json.loads(client.recv(256)) == {"other_pending": True}
    for sent, expected in [(True, True), (False, False), ("private", None), (0, None)]:
        client, peer = socket.socketpair()
        with client, peer:
            peer.sendall(json.dumps(dict(other_pending=sent, extra="hidden")).encode())
            peer.shutdown(socket.SHUT_WR)
            assert exchange(client, request) == {"other_pending": expected}
