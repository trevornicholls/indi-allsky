"""Policy-backed tools. No Flask session, database writer or approval authority."""
from contextlib import closing, contextmanager
import sqlite3

from pydantic import StrictInt, StrictStr

from .diagnostics import Diagnostics
from ..mcp_policy import disabled, panel_policy, permits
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


def _read_tools(database, camera_id, *, live, read_only):
    dataset = "live" if live else "isolated_copy"
    reader = SettingsReader(database, camera_id, direct=True)

    def current_policy():
        policy = reader.policy()
        if not read_only:
            return policy
        ceiling = disabled()
        ceiling["ENABLE"] = policy["ENABLE"]
        for area in ("CAPTURE", "PRESENTATION"):
            if permits(policy, area):
                ceiling[area] = "read"
        return ceiling

    server = create_mcp_server(database, camera_id, policy_reader=current_policy, direct=True, live=live)
    extra = {
        "discover_settings": set(), "explain_setting": {"name"}, "read_settings": {"names"},
    }
    server.allowed = {**server.allowed, **extra}
    server.areas = {**server.areas, **dict.fromkeys(extra, "CAPTURE")}

    @server.tool()
    def discover_settings() -> dict[str, object]:
        """Reviewed Capture settings and saved revision."""
        with reader.transaction() as conn:
            return dict(CaptureSettings(conn, camera_id, restricted=True, read_only=read_only).describe(), dataset=dataset)

    @server.tool()
    def explain_setting(name: StrictStr) -> dict[str, object]:
        """One reviewed Capture field. Offline reference only. Null entry means no matched excerpt."""
        with reader.transaction() as conn:
            settings = CaptureSettings(conn, camera_id, restricted=True, read_only=read_only)
            return dict(explain(name, settings), camera_id=camera_id, dataset=dataset)

    @server.tool()
    def read_settings(names: list[StrictStr]) -> dict[str, object]:
        """Saved values and last loaded revision marker. No effective camera telemetry."""
        with reader.transaction() as conn:
            return dict(CaptureSettings(conn, camera_id, restricted=True, read_only=read_only).read(names), dataset=dataset)

    return server, reader


def create_gateway_tools(database, camera_id, *, live=False):
    server, _ = _read_tools(database, camera_id, live=live, read_only=True)
    return server


def create_application_server(database, camera_id, *, live=False, commit=None, compare=None):
    server, reader = _read_tools(database, camera_id, live=live, read_only=False)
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
