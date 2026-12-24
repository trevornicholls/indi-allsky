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
