"""Synthetic application-save exercises. Never load a deployed encryption key."""
from copy import deepcopy

from cryptography.fernet import Fernet
import pytest

from indi_allsky.mcp_policy import disabled
from indi_allsky.config import IndiAllSkyConfigBase
from indi_allsky.mcp.capture_schema import CameraBounds, inventory, MODE_FIELDS
from indi_allsky.mcp.config_experiment import User, _revision
from indi_allsky.mcp.setting_schema import CAPTURE_FIELDS, discover
from tests.mcp.copy_qualification import (
    Camera, CopyWorkspace, DAY, GuardedConfig, Rejected, Revision, State, app, db, qualify,
)


def test_tab_permissions():
    grouped = inventory(CAPTURE_FIELDS)
    assert set(CAPTURE_FIELDS) == {k for k, (_, role) in grouped.items() if role == "reviewed"}
    assert all(grouped[key][0] == "camera" for key in MODE_FIELDS)
    assert grouped["DETECT_MASK"][1] == "restricted"
    assert grouped["STARTRAILS_MIN_STARS"][1] == "cross_group"
    assert not MODE_FIELDS.keys() & discover()["settings"].keys()


def test_missing_camera_information():
    with pytest.raises(ValueError):
        CameraBounds(None, 22, 1, 4, 1e-6, 3600)


@pytest.fixture
def encrypted(monkeypatch):
    key = Fernet.generate_key()
    monkeypatch.setitem(app.config, "PASSWORD_KEY", key.decode())
    base = deepcopy(IndiAllSkyConfigBase._base_config)
    base.update(MCP=dict(disabled(), ENABLE=True, CAPTURE="write"), ENCRYPT_PASSWORDS=True, IMAGE_STACK_COUNT=1, HIDDEN_FUTURE="opaque")
    base["CCD_CONFIG"]["EXPOSURE_CLASSNAME"] = "exposure_qhy5lii_c"
    for mode in ("DAY", "NIGHT", "MOONMODE"):
        base["CCD_CONFIG"][mode].update(GAIN=1.0 if mode == "DAY" else 22.0, BINNING=1)
    token = Fernet(key).encrypt(b"disposable").decode()
    base["ALLSKYMAP"].update(API_KEY_E=token, API_KEY="")
    with app.app_context():
        assert db.engine.url.database == ":memory:"
        tables = [model.__table__ for model in (User, Revision, Camera, State)]
        for table in tables:
            table.create(db.engine)
        db.session.add_all([
            User(id=1, username="system", email="test@example.invalid", password="!"),
            Camera(id=1, name="fixture", minGain=1, maxGain=22, minBinning=1, maxBinning=4,
                   minExposure=1e-6, maxExposure=3600),
            State(key="DB_CAMERA_ID", value="1"), State(key="CONFIG_ID", value="1"),
            _revision(base, "Synthetic", True),
        ])
        db.session.commit()
    try:
        yield token
    finally:
        with app.app_context():
            for table in reversed(tables):
                table.drop(db.engine)


def test_encrypted_roundtrip(encrypted):
    qualify()
    with app.app_context():
        rows = Revision.query.all()
        assert len(rows) == 3
        for row in rows:
            assert row.encrypted and row.data["HIDDEN_FUTURE"] == "opaque"
            assert row.data["ALLSKYMAP"]["API_KEY_E"] == encrypted
            assert row.data["ALLSKYMAP"]["API_KEY"] == ""


def test_capture_save_preserves_legacy_chart_slots(encrypted):
    legacy = {"CUSTOM_SLOT_1": "sensor_user_25", "VISIBLE_IDS": ["custom_1"]}
    with app.app_context():
        row = Revision.query.one()
        row.data = {**row.data, "CHARTS": legacy}
        db.session.commit()
    qualify()
    with app.app_context():
        assert [row.data["CHARTS"] for row in Revision.query.all()] == [legacy] * 3


def test_unreviewed_drift_aborts_before_insert(encrypted, monkeypatch):
    original = GuardedConfig._encryptPasswords

    def altered(self):
        data, flag = original(self)
        data["HIDDEN_FUTURE"] = "unexpected"
        return data, flag

    monkeypatch.setattr(GuardedConfig, "_encryptPasswords", altered)
    host = CopyWorkspace()
    proposal = host.prepare(1, {DAY: 5})
    host.approve(proposal)
    with pytest.raises(Rejected, match="drift"):
        host.commit(proposal["proposal_id"], 1)
    with app.app_context():
        assert Revision.query.count() == 1


def test_recorded_bounds_and_camera_drift(encrypted):
    with app.app_context():
        db.session.get(Camera, 1).maxGain = 21
        db.session.commit()
    with pytest.raises(Rejected):
        CopyWorkspace()  # Saved ceilings would require clipping.
    with app.app_context():
        db.session.get(Camera, 1).maxGain = 22
        db.session.commit()
    host = CopyWorkspace()
    proposal = host.prepare(1, {DAY: 3})
    host.approve(proposal)
    with app.app_context():
        db.session.get(Camera, 1).maxBinning = 2
        db.session.commit()
    with pytest.raises(Rejected, match="Camera changed"):
        host.commit(proposal["proposal_id"], 1)
    with app.app_context():
        assert Revision.query.count() == 1


def test_admin_review_and_selective_rollback(encrypted, monkeypatch):
    from indi_allsky.mcp.proposals import CaptureSettings, audit_note

    from passlib.hash import argon2
    from flask_wtf.csrf import generate_csrf
    from indi_allsky.flask.misc import reset_rate_limits
    reset_rate_limits()
    for key, value in dict(LOGIN_DISABLED=False, WTF_CSRF_ENABLED=True, LOCAL_AUTH_ENABLE=True,
                           SESSION_PROTECTION=None, SESSION_COOKIE_SECURE=False).items():
        monkeypatch.setitem(app.config, key, value)
    with app.app_context():
        db.session.add(User(id=2, username="reviewer", email="admin@example.invalid",
                            password=argon2.hash("fixture"), active=True, staff=True, admin=True))
        db.session.commit()
        view = CaptureSettings(db.session.connection().connection.driver_connection, 1, write=True)
        change = view.prepare(1, {DAY: 3, "IMAGE_SCALE": 80})

    client = app.test_client()

    with app.test_request_context():
        from flask import session as flask_session
        token = generate_csrf()
        with client.session_transaction() as sess:
            sess["csrf_token"] = flask_session["csrf_token"]

    def send(action, proposal, code=200, password="fixture"):
        body = dict(action=action, proposal=proposal)
        if action == "approve":
            body["operator_password"] = password
        response = client.post("/indi-allsky/ajax/mcp-review",
                               json=body, headers={"X-CSRFToken": token})
        assert response.status_code == code
        assert encrypted.encode() not in response.data
        return response.json

    with client.session_transaction() as session:
        session.update(_user_id="2", _fresh=False)
    send("preview", change, 403)
    with client.session_transaction() as session:
        session["_fresh"] = True
    assert client.post("/indi-allsky/ajax/mcp-review",
                       json=dict(action="preview", proposal=change)).status_code == 400
    send("approve", change, 409)
    send("preview", change)
    send("approve", change, 403, "wrong")
    malformed = deepcopy(change)
    malformed["diff"][DAY]["before"] = True
    send("preview", malformed, 409)
    browser = deepcopy(change)
    browser["diff"][DAY].update(before=1, after=3)
    assert send("preview", browser)["proposal"] == change
    with client.session_transaction() as session:
        session["mcp_review"] = session["mcp_review"][:2] + [0]
    send("approve", browser, 409)
    send("preview", browser)
    assert send("approve", browser)["runtime_applied"] is False
    send("preview", change, 409)
    with app.app_context():
        row = db.session.get(Revision, 2)
        assert row.user_id == 2 and row.note == audit_note(change)
        view = CaptureSettings(db.session.connection().connection.driver_connection, 1, write=True)
        undo = view.prepare(2, {DAY: None}, undo=2)
    send("preview", undo)
    with monkeypatch.context() as scope:
        original = GuardedConfig.save

        def after_commit(self, *args):
            original(self, *args)
            raise RuntimeError("post-commit test")

        scope.setattr(GuardedConfig, "save", after_commit)
        assert send("approve", undo, 503)["error"] == "CHECK_SAVED_REVISION"
    send("preview", undo, 409)
    with app.app_context():
        row = db.session.get(Revision, 3)
        assert row.data["CCD_CONFIG"]["DAY"]["GAIN"] == 1
        assert row.data["IMAGE_SCALE"] == 80
        assert row.data["ALLSKYMAP"]["API_KEY_E"] == encrypted
        assert row.data["HIDDEN_FUTURE"] == "opaque"
        assert row.note == audit_note(undo)


def test_stale_automatic_restore_and_revert(encrypted, monkeypatch):
    from indi_allsky.config import IndiAllSkyConfig, IndiAllSkyConfigUtil, ConfigSaveException
    from indi_allsky.mcp.proposals import CaptureSettings, audit_note
    with app.app_context():
        stale = IndiAllSkyConfig()
        assert stale.config["MCP"]["ENABLE"]
        view = CaptureSettings(db.session.connection().connection.driver_connection, 1, write=True)
        proposed = view.prepare(1, {"IMAGE_SCALE": 79})
        current = IndiAllSkyConfig()
        current.config["IMAGE_SCALE"] = 79
        current.save("system", audit_note(proposed))
        # Model the result of the separately exercised admin revocation.
        row = deepcopy(db.session.get(Revision, 2).data)
        row["MCP"] = disabled()
        db.session.add(_revision(row, "Revoke", True))
        db.session.commit()
        with pytest.raises(ConfigSaveException, match="changed"):
            stale.save("system", "Stale ordinary tab")
        stale.save_runtime({"CAPTURE_PAUSE": True}, "Pause")
        stale.save_runtime({"LOCATION_LATITUDE": 1, "LOCATION_LONGITUDE": 2,
                            "LOCATION_ELEVATION": 3}, "Location")
        saved = IndiAllSkyConfig()
        assert saved.config["CAPTURE_PAUSE"] and saved.config["LOCATION_ELEVATION"] == 3
        assert saved.config["IMAGE_SCALE"] == 79 and saved.config["MCP"] == disabled()
        assert stale.config_id == 1
        assert db.session.get(Revision, 5).data["ALLSKYMAP"]["API_KEY_E"] == row["ALLSKYMAP"]["API_KEY_E"]
        monkeypatch.setattr("builtins.input", lambda _: "y")
        saved.config["IMAGE_SCALE"] = 80
        with pytest.raises(ConfigSaveException, match="conflicts"):
            saved.save("system", "Unattended import", restoring=True)
        saved.config["IMAGE_SCALE"] = 79
        saved.config["MCP"] = stale.config["MCP"]
        saved.save("system", "Upload", restoring=True)
        assert IndiAllSkyConfig().config["MCP"] == disabled()
        assert IndiAllSkyConfig().config["IMAGE_SCALE"] == 79
        IndiAllSkyConfigUtil()._revert(config_id=1)
        restored = IndiAllSkyConfig()
        assert restored.config["IMAGE_SCALE"] == stale.config["IMAGE_SCALE"]
        assert restored.config["MCP"] == disabled()
        assert restored.config["ALLSKYMAP"]["API_KEY"] == "disposable"


@pytest.mark.parametrize("setting,value", [
    ("CCD_EXPOSURE_MAX", 16), ("CCD_EXPOSURE_MAX", 15.0000001),
    ("CCD_EXPOSURE_DEF", 0.00000001), ("CCD_EXPOSURE_MIN_DAY", 0.00000001)])
def test_effective_exposure_ceiling(encrypted, setting, value):
    from indi_allsky.mcp.proposals import CaptureSettings
    with app.app_context():
        view = CaptureSettings(db.session.connection().connection.driver_connection, 1, write=True)
        with pytest.raises(Rejected):
            view.prepare(1, {setting: value})
        db.session.get(Camera, 1).maxExposure = 10
        db.session.commit()
        view = CaptureSettings(db.session.connection().connection.driver_connection, 1, write=True)
        with pytest.raises(Rejected):
            view.prepare(1, {"CCD_EXPOSURE_MAX": 11})


@pytest.mark.parametrize("case", ["normal", "missing_parent", "ordinary_note", "superseded",
                                  "missing_field", "orphan_edit", "changed_back"])
def test_unattended_upgrade_reload(encrypted, case, tmp_path, monkeypatch, caplog):
    import json
    from indi_allsky.config import IndiAllSkyConfig, IndiAllSkyConfigUtil
    from indi_allsky.mcp.proposals import CaptureSettings, audit_note

    with app.app_context():
        view = CaptureSettings(db.session.connection().connection.driver_connection, 1, write=True)
        proposal = view.prepare(1, {"IMAGE_SCALE": 79})
        note = audit_note(proposal)
        parent = db.session.get(Revision, 1)
        changed = deepcopy(parent.data)
        changed["IMAGE_SCALE"] = 79
        if case == "ordinary_note":
            note = "mcp1 enabled for testing"
        if case == "missing_field":
            parent.data = {k: v for k, v in parent.data.items() if k != "IMAGE_SCALE"}
        db.session.add(_revision(changed, note, True))
        db.session.commit()
        if case in ("missing_parent", "orphan_edit"):
            monkeypatch.setattr("builtins.input", lambda _: "y")
            IndiAllSkyConfigUtil()._delete(config_id=1)
        if case in ("superseded", "changed_back"):
            edit = IndiAllSkyConfig()
            edit.config["IMAGE_SCALE"] = 74
            edit.save("system", "Intentional later change")
            if case == "changed_back":
                edit.config["IMAGE_SCALE"] = 79
                edit.save("system", "Intentional return to old value")
        cfg = IndiAllSkyConfig()
        payload = deepcopy(cfg.config)
        payload["MCP"] = disabled()
        payload["LOCATION_ELEVATION"] = 77
        if case in ("superseded", "changed_back", "missing_field", "orphan_edit"):
            payload["IMAGE_SCALE"] = 73
        path = tmp_path / "reload.json"
        path.write_text(json.dumps(payload))
        with path.open() as source:
            IndiAllSkyConfigUtil()._load(config=source, force=True)
        result = IndiAllSkyConfig()
        assert result.config["MCP"] == cfg.config["MCP"]
        assert result.config["IMAGE_SCALE"] == payload["IMAGE_SCALE"]
        assert result.config["LOCATION_ELEVATION"] == 77
        if case in ("missing_field", "orphan_edit"):
            assert "Skipping" in caplog.text
        if case == "missing_parent":
            view = CaptureSettings(db.session.connection().connection.driver_connection, 1, write=True)
            with pytest.raises(Rejected):
                view.prepare(result.config_id, {"IMAGE_SCALE": None}, undo=2)


def test_owner_revoke_without_login(encrypted, monkeypatch):
    from indi_allsky.config import IndiAllSkyConfigUtil
    monkeypatch.setitem(app.config, "LOGIN_DISABLED", True)
    with app.app_context():
        before = deepcopy(db.session.get(Revision, 1).data)
    IndiAllSkyConfigUtil().mcp_revoke()
    IndiAllSkyConfigUtil().mcp_revoke()
    with app.app_context():
        assert Revision.query.count() == 2
        before["MCP"]["ENABLE"] = False
        assert db.session.get(Revision, 2).data == before


def test_exact_audit_notes():
    from indi_allsky.mcp_policy import AUDIT_NOTE, reserved_note
    valid = "MCP1 4 0 " + "a" * 64
    assert AUDIT_NOTE.fullmatch(valid)
    for note in (valid.lower(), valid + " ", "Mcp1 note", " MCP1 note", "MCP1 0 0 " + "a" * 64):
        assert reserved_note(note)
        assert not AUDIT_NOTE.fullmatch(note)


def test_direct_encrypted_save_and_uncertain_response(encrypted, monkeypatch):
    from indi_allsky.flask.mcp_commit import _save
    from indi_allsky.flask.mcp_review import GuardedConfig as Native
    from indi_allsky.mcp.proposals import CaptureSettings

    monkeypatch.setitem(app.config, "LOGIN_DISABLED", False)
    monkeypatch.setitem(app.config, "LOCAL_AUTH_ENABLE", True)
    with app.app_context():
        row = db.session.get(Revision, 1)
        row.data = dict(row.data, MCP=dict(row.data["MCP"], DIRECT_SAVE=True))
        db.session.commit()
        view = CaptureSettings(db.session.connection().connection.driver_connection, 1, write=True)
        proposal = view.prepare(1, {"IMAGE_SCALE": 81})
        store = Native.store

        def lost_reply(self, *args, **kwargs):
            store(self, *args, **kwargs)
            raise RuntimeError("after commit")

        monkeypatch.setattr(Native, "store", lost_reply)
        assert _save(proposal) == {"error": "CHECK_SAVED_REVISION"}
        assert _save(proposal) == {"error": "REVISION_CONFLICT"}
        saved = db.session.get(Revision, 2)
        assert saved.encrypted and saved.data == dict(row.data, IMAGE_SCALE=81)
        assert saved.data["ALLSKYMAP"]["API_KEY_E"] == encrypted


def test_capture_advice(encrypted):
    from indi_allsky.mcp.proposals import CaptureSettings
    with app.app_context():
        from indi_allsky.flask.mcp_commit import _other_pending

        def preview(patch):
            view = CaptureSettings(db.session.connection().connection.driver_connection, 1,
                                   write=True, compare=_other_pending)
            return view.prepare(view.revision, patch)["advice"]

        def codes(patch):
            return {w["code"] for w in preview(patch)["warnings"]}

        data = deepcopy(db.session.get(Revision, 1).data)
        data["YOUTUBE"]["TAGS"] = ["a", "b"]
        db.session.get(Revision, 1).data = deepcopy(data)
        db.session.commit()
        for name in ("IMAGE_FLIP_H", "IMAGE_FLIP_V"):
            assert codes({name: not data[name]}) == {"NOT_LOADED", "IMAGE_GEOMETRY"}
        for patch in ({"CCD_CONFIG__NIGHT__GAIN": 21}, {"CCD_EXPOSURE_MAX": 14}):
            assert codes(patch) == {"NOT_LOADED", "JSQM_SCALE"}
        assert codes({DAY: 3}) == {"NOT_LOADED"}
        assert codes({"CCD_CONFIG__MOONMODE__GAIN": 19}) == {"NOT_LOADED"}
        assert db.session.query(Revision).count() == 1
        data["YOUTUBE"]["TAGS"].reverse()
        data["MCP"]["DIRECT_SAVE"] = True
        db.session.add(_revision(dict(reversed(list(data.items()))), "Policy", True))
        db.session.commit()
        assert codes({DAY: 3}) == {"NOT_LOADED"}
        data["IMAGE_SCALE"] = 89
        db.session.add(_revision(deepcopy(data), "Reviewed", True))
        db.session.commit()
        check = preview({DAY: 3})
        assert check["pending_settings"] == ["IMAGE_SCALE"] and check["other_pending"] is False
        assert codes({DAY: 3}) == {"NOT_LOADED", "OTHERS_PENDING"}
        data["HIDDEN_FUTURE"] = "private fixture"
        db.session.add(_revision(data, "Opaque", True))
        db.session.commit()
        check = preview({"IMAGE_SCALE": 80})
        assert check["pending_settings"] == [] and check["other_pending"] is True
        assert "private" not in str(check) and "HIDDEN" not in str(check) and encrypted not in str(check)
        assert "OTHERS_PENDING" in codes({"IMAGE_SCALE": 80})
        db.session.query(State).filter_by(key="CONFIG_ID").update({"value": "999"})
        db.session.commit()
        unknown = preview({DAY: 3})
        assert unknown["comparison"] == "cannot compare"
        assert "CANNOT_COMPARE" in {item["code"] for item in unknown["warnings"]}
        assert unknown["other_pending"] is unknown["reload_required"] is None


def test_wiki_bundle(encrypted, monkeypatch):
    import hashlib
    import json
    from pathlib import Path
    from indi_allsky.mcp import reference
    from indi_allsky.mcp.proposals import CaptureSettings
    wiki = Path(__file__).parents[2] / "docs/wiki" / reference.PAGE
    assert hashlib.sha256(wiki.read_bytes()).hexdigest() == reference.SHA256
    import re
    rows = {parts[1].strip(): re.sub(r"^\((bool|int|float|str|string|dict|array)\) ", "", parts[3].strip()) for line in wiki.read_text().splitlines()
            if len(parts := line.split("|")) >= 5}
    with app.app_context():
        view = CaptureSettings(db.session.connection().connection.driver_connection, 1)
        for key in CAPTURE_FIELDS:
            result = reference.explain(key, view)
            label = key.replace("CCD_CONFIG__", "> ").replace("__", " > ")
            assert result["entry"] == rows.get(label)
            assert result["explanation"]
            assert result["reference_only"] and set(result["same_tab"]) <= view.values.keys()
            assert len(json.dumps(result).encode()) < 2048
        monkeypatch.setattr(reference, "__version__", "different")
        info = reference.explain("IMAGE_SCALE", view)
        assert info["page"] is info["entry"] is info["local_note"] is None

def test_private_comparison(encrypted, monkeypatch):
    from indi_allsky.flask.mcp_commit import _preview, _other_pending
    from indi_allsky.mcp.proposals import CaptureSettings

    monkeypatch.setitem(app.config, "LOGIN_DISABLED", False)
    monkeypatch.setitem(app.config, "LOCAL_AUTH_ENABLE", True)
    with app.app_context():
        data = deepcopy(db.session.get(Revision, 1).data)
        data["MCP"]["DIRECT_SAVE"] = True
        cipher = Fernet(app.config["PASSWORD_KEY"].encode())
        for rev, secret, expected in [(2, b"disposable", False), (3, b"changed", True), (4, None, None)]:
            token = cipher.encrypt(secret).decode() if secret else "malformed"
            assert token != encrypted
            data["ALLSKYMAP"]["API_KEY_E"] = token
            db.session.add(_revision(deepcopy(data), "Fixture", True))
            db.session.commit()
            request = dict(compare_revision=rev, loaded_revision=1)
            assert _preview(request) is expected
            assert _preview(dict(request, loaded_revision=2)) is None
            assert _preview(dict(request, extra=True)) is None
            view = CaptureSettings(db.session.connection().connection.driver_connection,
                                   1, write=True, compare=_other_pending)
            advice = view.prepare(rev, {"IMAGE_SCALE": 81})["advice"]
            assert advice["other_pending"] is expected
            codes = {w["code"] for w in advice["warnings"]}
            assert ("OTHERS_PENDING" in codes) == (expected is True)
            assert ("CANNOT_COMPARE" in codes) == (expected is None)
            for text in (token, encrypted, "disposable", "changed", "ALLSKYMAP", "API_KEY"):
                assert text not in str(advice)
        data["MCP"]["ENABLE"] = False
        data["ALLSKYMAP"]["API_KEY_E"] = encrypted
        db.session.add(_revision(data, "Revoked", True))
        db.session.commit()
        assert _preview(dict(compare_revision=5, loaded_revision=1)) is None
        assert db.session.query(Revision).count() == 5


def test_gateway_native_audit_and_rollback(encrypted, monkeypatch):
    import json
    import os
    import socket
    from types import SimpleNamespace
    from indi_allsky.flask import mcp_commit
    from indi_allsky.mcp.proposals import CaptureSettings

    monkeypatch.setitem(app.config, "LOGIN_DISABLED", False)
    monkeypatch.setitem(app.config, "LOCAL_AUTH_ENABLE", True)
    monkeypatch.setattr(mcp_commit.pwd, "getpwnam", lambda name: SimpleNamespace(
        pw_uid=os.getuid() if name == "indi-mcp-ro" else -1))

    def send(proposal):
        client, peer = socket.socketpair()
        with client, peer:
            client.sendall(json.dumps(proposal).encode())
            client.shutdown(socket.SHUT_WR)
            mcp_commit.handle(peer)
            return json.loads(client.recv(4096))

    with app.app_context():
        row = db.session.get(Revision, 1)
        original = dict(row.data, MCP=dict(row.data["MCP"], DIRECT_SAVE=True))
        row.data = original
        db.session.commit()
        view = CaptureSettings(db.session.connection().connection.driver_connection, 1, write=True)
        change = view.prepare(1, {"IMAGE_SCALE": 81})
    assert send(change)["saved_revision"] == 2
    assert send(change)["error"] == "REVISION_CONFLICT"
    with app.app_context():
        assert db.session.get(Revision, 2).note.endswith(" client=indi-mcp-ro")
        view = CaptureSettings(db.session.connection().connection.driver_connection, 1, write=True)
        undo = view.prepare(2, {"IMAGE_SCALE": None}, undo=2)
    assert send(undo)["runtime_applied"] is False
    with app.app_context():
        restored = db.session.get(Revision, 3)
        assert restored.data == original and restored.note.endswith(" client=indi-mcp-ro")
