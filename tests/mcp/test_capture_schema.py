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
        with pytest.raises(ConfigSaveException, match="conflicts"):
            IndiAllSkyConfigUtil()._revert(config_id=1)
        saved.config["MCP"] = stale.config["MCP"]
        saved.save("system", "Upload", restoring=True)
        assert IndiAllSkyConfig().config["MCP"] == disabled()
        assert IndiAllSkyConfig().config["IMAGE_SCALE"] == 79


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
