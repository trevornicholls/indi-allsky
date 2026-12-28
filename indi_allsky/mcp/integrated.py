"""Policy-backed tools. No Flask session, database writer or approval authority."""
from contextlib import closing, contextmanager
import json
import sqlite3

from pydantic import StrictInt, StrictStr

from .diagnostics import Diagnostics
from ..mcp_policy import panel_policy, permits
from .proposals import CaptureSettings, policy_row
from .reference import explain
from .server import create_mcp_server


def _authorize(action, table, column, database, source):
    if action == sqlite3.SQLITE_TRANSACTION and table == "BEGIN":
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_SELECT and not source:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION and column in ("->", "like") and not source:
        return sqlite3.SQLITE_OK
    allowed = {
        "config": ("id", "data", "createDate", "note", "user_id"),
        "camera": ("id", "local", "hidden", "minGain", "maxGain", "minBinning", "maxBinning", "minExposure", "maxExposure"),
        "state": ("key", "value"),
    }
    if (action == sqlite3.SQLITE_READ and database == "main" and not source
            and column in allowed.get(table, ())):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


class SettingsReader(Diagnostics):
    @contextmanager
    def transaction(self):
        # No caller-supplied SQL or JSON paths. Diagnostics retain their own authorizer.
        with closing(self._connect()) as conn:
            conn.set_authorizer(_authorize)
            yield conn

    def policy(self):
        with self.transaction() as conn:
            return panel_policy(policy_row(conn)[1])


def create_application_server(database, camera_id, *, live=False, commit=None, compare=None):
    dataset = "live" if live else "isolated_copy"
    reader = SettingsReader(database, camera_id, direct=True)
    server = create_mcp_server(database, camera_id, policy_reader=reader.policy, direct=True, live=live)
    extra = {
        "discover_settings": set(), "explain_setting": {"name"}, "read_settings": {"names"},
    }
    server.allowed = {**server.allowed, **extra}
    server.areas = {**server.areas, **dict.fromkeys(extra, "CAPTURE")}

    @server.tool()
    def discover_settings() -> dict[str, object]:
        """Reviewed Capture settings and saved revision."""
        with reader.transaction() as conn:
            return dict(CaptureSettings(conn, camera_id, restricted=True).describe(), dataset=dataset)

    @server.tool()
    def explain_setting(name: StrictStr) -> dict[str, object]:
        """One reviewed Capture field. Offline reference only. Null entry means no matched excerpt."""
        with reader.transaction() as conn:
            settings = CaptureSettings(conn, camera_id, restricted=True)
            return dict(explain(name, settings), camera_id=camera_id, dataset=dataset)

    @server.tool()
    def read_settings(names: list[StrictStr]) -> dict[str, object]:
        """Saved values and last loaded revision marker. No effective camera telemetry."""
        with reader.transaction() as conn:
            return dict(CaptureSettings(conn, camera_id, restricted=True).read(names), dataset=dataset)

    for area, fields in _SUMMARIES.items():
        name = "read_" + area.lower() + "_summary"
        server.allowed[name] = set()
        server.areas[name] = area
        server.tool(name=name, description="Saved switches or intervals: " + ", ".join(fields)
                    + (". Includes AllskyTeam registration and Unix update times." if area == "SHARING" else "")
                    + " Missing or invalid values are null. No operational changes.")(
                        _summary(reader, area, fields, dataset))

    server.allowed.update(prepare_change={"expected_revision", "patch"},
                          prepare_rollback={"expected_revision", "change_revision", "name"})
    server.requires_write = {"prepare_change", "prepare_rollback"}
    server.areas.update(dict.fromkeys(server.requires_write, "CAPTURE"))

    @server.tool()
    def prepare_change(expected_revision: StrictInt, patch: dict[str, object]) -> dict[str, object]:
        """Discuss exact changes and advice before saving. Null other_pending means unknown. Saves nothing."""
        with reader.transaction() as conn:
            return CaptureSettings(conn, camera_id, write=True, restricted=True, compare=compare).prepare(expected_revision, patch)

    @server.tool()
    def prepare_rollback(expected_revision: StrictInt, change_revision: StrictInt,
                         name: StrictStr) -> dict[str, object]:
        """Discuss the selective rollback and advice before saving. Saves nothing."""
        with reader.transaction() as conn:
            return CaptureSettings(conn, camera_id, write=True, restricted=True, compare=compare).prepare(
                expected_revision, {name: None}, undo=change_revision)

    if commit is not None:
        server.allowed["commit_proposal"] = {"proposal"}
        server.areas["commit_proposal"] = "CAPTURE"
        server.requires_write.add("commit_proposal")

        @server.tool()
        def commit_proposal(proposal: dict[str, object]) -> dict[str, object]:
            """Save only after discussing the exact values with the user. Never reloads.
            Pass the complete prepare_change or prepare_rollback result unchanged.
            Client confirmation is not independent approval. Check the saved revision
            before retrying if the outcome is uncertain.
            """
            return commit(proposal)

    return server


# Fixed scalar projections. Never take a column, key or path from the caller.
_SUMMARIES = {
    "ADMIN": ("BACKUP_DB_PERIOD_DAYS", "IMAGE_EXPIRE_DAYS", "IMAGE_RAW_EXPIRE_DAYS",
              "IMAGE_FITS_EXPIRE_DAYS", "TIMELAPSE_EXPIRE_DAYS"),
    "STORAGE": ("FILETRANSFER.UPLOAD_IMAGE", "FILETRANSFER.UPLOAD_VIDEO",
                "FILETRANSFER.UPLOAD_METADATA", "S3UPLOAD.ENABLE", "SYNCAPI.ENABLE"),
    "TELEMETRY": ("MQTTPUBLISH.ENABLE", "DEW_HEATER.ENABLE_DAY", "DEW_HEATER.THOLD_ENABLE",
                  "FAN.ENABLE_DAY", "FAN.THOLD_ENABLE"),
    "SHARING": ("ALLSKYTEAM_MAP.ENABLE", "ALLSKYMAP.ENABLE", "ALLSKYMAP.UPLOAD_IMAGE",
                "ALLSKYMAP.INTERVAL", "YOUTUBE.ENABLE"),
    "TRACKING": ("ADSB.ENABLE", "ADSB.LABEL_ENABLE", "SATELLITE_TRACK.ENABLE",
                 "SATELLITE_TRACK.DAYTIME_TRACK", "SATELLITE_TRACK.LABEL_ENABLE"),
}


def _scalar(raw, numeric=False):
    value = json.loads(raw or "null")
    if numeric:
        return value if type(value) is int and 0 <= value <= 2147483647 else None
    return value if type(value) is bool else None


def _timestamp(raw):
    value = json.loads(raw or "null")
    return value if type(value) in (int, float) and 0 <= value < 4102444800 else None


def _summary(reader, area, fields, dataset):
    columns = ", ".join("data -> '$." + key + "'" for key in fields)

    def summary() -> dict[str, object]:
        with reader.transaction() as conn:
            revision, policy = policy_row(conn)
            if not permits(panel_policy(policy), area):
                raise PermissionError
            row = conn.execute("SELECT " + columns + " FROM config WHERE id=?", (revision,)).fetchone()
            saved = {key: _scalar(raw, key.endswith("_DAYS") or key in
                                  ("FILETRANSFER.UPLOAD_IMAGE", "ALLSKYMAP.INTERVAL"))
                     for key, raw in zip(fields, row)}
            result = dict(area=area, saved_revision=revision, saved=saved, dataset=dataset,
                          writable=False, effective_runtime=None)
            if area == "SHARING":
                status = conn.execute(
                    "SELECT value -> '$.registered', value -> '$.needs_review', "
                    "value -> '$.last_attempt', value -> '$.last_success' "
                    "FROM state WHERE key='GLOBAL_MAP_STATE'").fetchone()
                result["allskyteam_map"] = None if not status else dict(
                    registered=_scalar(status[0]), needs_review=_scalar(status[1]),
                    last_attempt_unix=_timestamp(status[2]), last_success_unix=_timestamp(status[3]))
            return result

    return summary
