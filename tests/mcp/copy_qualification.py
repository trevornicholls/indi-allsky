"""Offline test adapter. Run only in the isolated harness with a disposable DB."""
import asyncio
from contextlib import contextmanager
from copy import deepcopy
import json
import os
from pathlib import Path

from cryptography.fernet import Fernet
from mcp.server.mcpserver.exceptions import ToolError

from indi_allsky.config import IndiAllSkyConfig, app, db
from indi_allsky.flask.models import IndiAllSkyDbCameraTable as Camera
from indi_allsky.mcp.capture_schema import CameraBounds, MODE_FIELDS
from indi_allsky.mcp.config_experiment import FixtureWorkspace, Revision, State, create_config_server
from indi_allsky.mcp.setting_schema import CAPTURE_FIELDS, Rejected, apply_patch, project


def canonical(data):
    return json.dumps(data, sort_keys=True, allow_nan=False)


class GuardedConfig(IndiAllSkyConfig):
    """Stop before the native revision insert if anything else would change."""

    def _setConfigEntry(self, config, user_entry, note, encrypted):
        # Only synthetic encrypted fixtures have a key. Compare encrypted fields
        # by content and retain their exact original representation on equality.
        if encrypted:
            cipher = Fernet(app.config["PASSWORD_KEY"].encode())
            for group, fields in self.expected.items():
                if isinstance(fields, dict):
                    for key, value in fields.items():
                        if key.endswith("_E") and value:
                            if cipher.decrypt(config[group][key].encode()) == cipher.decrypt(value.encode()):
                                config[group][key] = value
        if encrypted != self.encrypted or canonical(config) != canonical(self.expected):
            raise Rejected("Unexpected configuration drift")
        return super()._setConfigEntry(config, user_entry, note, encrypted)


class CopyWorkspace(FixtureWorkspace):
    def __init__(self):
        with self._session() as session:
            self._camera, bounds = self._camera_info(session)
            project(self._latest(session).data, bounds)
            self._initialize(bounds)

    @staticmethod
    def _camera_info(session):
        camera_id = int(session.get(State, "DB_CAMERA_ID").value)
        return camera_id, CameraBounds.from_camera(session.get(Camera, camera_id))

    @contextmanager
    def _session(self):
        with app.app_context():
            url = db.engine.url
            if url.drivername != "sqlite" or url.query:
                raise RuntimeError("Fixture SQLite only")
            if url.database != ":memory:":
                path = Path(os.environ["TMPDIR"]) / "qualification.sqlite"
                if (url.database != str(path) or path.resolve() != path or not path.is_file()
                        or path.stat().st_nlink != 1 or path.stat().st_mode & 0o077
                        or path.parent.stat().st_mode & 0o077):
                    raise RuntimeError("Private working copy required")
            yield db.session()

    def _save(self, session, row, patch, note):
        if self._camera_info(session) != (self._camera, self._bounds):
            raise Rejected("Camera changed")
        expected = apply_patch(row.data, patch)
        cfg = GuardedConfig()
        if cfg.config_id != row.id:
            raise Rejected("Revision conflict")
        cfg.expected = expected
        cfg.encrypted = row.encrypted
        cfg.config = apply_patch(cfg.config, patch)
        return cfg.save("system", note).id

    def close(self):
        # Flask tears down each scoped session. The harness owns its engine.
        self._changes.clear()
        self._pending = None
        self._approved = False


DAY, NIGHT, MOON = (f"CCD_CONFIG__{mode}__GAIN" for mode in ("DAY", "NIGHT", "MOONMODE"))


def qualify():
    """Exercise the actual in-process SDK without rendering private database data."""
    host = CopyWorkspace()
    server = create_config_server(host)

    def call(tool, **args):
        result = asyncio.run(server.call_tool(tool, args))
        assert not result.is_error
        return result.structured_content

    def denied(tool, **args):
        try:
            call(tool, **args)
        except ToolError:
            return
        raise AssertionError("Expected rejection")

    def approve(proposal):
        assert proposal == host.review()
        host.approve(proposal)
        result = call("commit_proposal", expected_revision=proposal["expected_revision"],
                      proposal_id=proposal["proposal_id"])
        assert not result["runtime_applied"] and result["fixture_loaded_revision"] == loaded
        return result["saved_revision"]

    schema = call("discover_settings")
    assert set(schema["settings"]) == set(CAPTURE_FIELDS)
    read = call("read_settings", names=list(CAPTURE_FIELDS))
    assert read["effective_runtime"] is None
    loaded = read["fixture_loaded"]["revision"]
    rev = read["saved"]["revision"]
    values = read["saved"]["values"]
    with host._session() as session:
        baseline = deepcopy(session.get(Revision, rev).data)
    print("PASS discovery, read and loaded marker")
    for key, (_, leaf) in MODE_FIELDS.items():
        gain = leaf == "GAIN"
        spec = schema["settings"][key]
        assert spec["writable"] == gain and spec["camera_range"] == ([1, 22] if gain else [1, 4])
        for bad in ([0, 23, 1.5, True] if gain else [0, 2, 5, 1.5]):
            denied("prepare_change", expected_revision=rev, patch={key: bad})
    denied("prepare_change", expected_revision=rev, patch={DAY: 7, MOON: 5})
    denied("prepare_change", expected_revision=rev, patch={DAY: 7, NIGHT: 5})
    for key in ("ALLSKYMAP__API_KEY", "CCD_CONFIG", "DETECT_MASK", "UNKNOWN"):
        denied("read_settings", names=[key])
        denied("prepare_change", expected_revision=rev, patch={key: 1})
    print("PASS mode limits, bin interlock and denied fields")
    patch = {DAY: 3.0, NIGHT: 20.0, MOON: 19.0, "IMAGE_SCALE": 80 if values["IMAGE_SCALE"] != 80 else 90}
    proposal = call("prepare_change", expected_revision=rev, patch=patch)
    assert proposal["diff"] == {k: {"before": values[k], "after": v} for k, v in patch.items()}
    denied("commit_proposal", expected_revision=rev, proposal_id=proposal["proposal_id"])
    other = CopyWorkspace()
    stale = other.prepare(rev, {DAY: 5})
    other.approve(stale)
    changed = approve(proposal)
    try:
        other.commit(stale["proposal_id"], rev)
    except Rejected as exc:
        assert str(exc) == "Revision conflict"
    else:
        raise AssertionError("Stale writer")
    denied("prepare_change", expected_revision=rev, patch={DAY: 5})
    print("PASS approved native save and competing stale writer")
    undo = call("prepare_rollback", expected_revision=changed, change_revision=changed, name=DAY)
    assert undo["diff"] == {DAY: {"before": patch[DAY], "after": values[DAY]}}
    final = approve(undo)
    read = call("read_settings", names=list(CAPTURE_FIELDS))
    assert read["saved"]["revision"] == final and read["fixture_loaded"]["revision"] == loaded
    assert read["effective_runtime"] is None
    with host._session() as session:
        for i, edits in ((rev, {}), (changed, patch), (final, {k: v for k, v in patch.items() if k != DAY})):
            assert canonical(session.get(Revision, i).data) == canonical(apply_patch(baseline, edits))
    print("PASS selective rollback, exact unrelated payload and unchanged loaded marker")
