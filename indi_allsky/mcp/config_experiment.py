"""Offline, in-process configuration exercise. No connection string or live adapter."""

from copy import deepcopy
from datetime import datetime, timezone
import json
import secrets
from threading import RLock
import time

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import StrictInt, StrictStr
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from ..flask.models import IndiAllSkyDbConfigTable as Revision
from ..flask.models import IndiAllSkyDbStateTable as State
from ..flask.models import IndiAllSkyDbUserTable as User
from ..mcp_policy import permits, saved_policy
from ..version import __config_level__
from .setting_schema import (CAPTURE_FIELDS, Rejected, apply_patch, discover,
                             project, require_fields, validate)


def _revision(data, note, encrypted):
    # Preserve the stored representation, including opaque encrypted values.
    # Never run a WebUI handler or decrypt, re-encrypt or validate unrelated fields.
    return Revision(createDate=datetime.now(timezone.utc).replace(tzinfo=None),
                    level=__config_level__, data=data, encrypted=encrypted,
                    note=note, user_id=1)


class FixtureWorkspace:
    """One private memory database and approval channel per trusted test host."""

    def __init__(self, fixture):
        project(fixture)
        self._engine = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                                     connect_args={"check_same_thread": False},
                                     hide_parameters=True)
        self._initialize(None)
        for model in (User, Revision, State):
            model.__table__.create(self._engine)
        with Session(self._engine) as session, session.begin():
            session.add(User(id=1, username="fixture-reviewer", active=False,
                             email="reviewer@example.invalid", password="!"))
            session.add(_revision(deepcopy(fixture), "Fixture baseline",
                                  bool(fixture.get("ENCRYPT_PASSWORDS"))))
            session.add(State(key="CONFIG_ID", value="1"))

    def _initialize(self, bounds):
        self._bounds = bounds
        self._lock = RLock()
        self._pending = None
        self._approved = False
        self._changes = {}

    def _session(self):
        return Session(self._engine)

    def _save(self, session, row, patch, note):
        new = _revision(apply_patch(row.data, patch), note, row.encrypted)
        session.add(new)
        session.flush()
        revision = new.id
        session.commit()
        return revision

    def close(self):
        with self._lock:
            self._engine.dispose()
            self._pending = None
            self._approved = False
            self._changes.clear()

    @staticmethod
    def _latest(session, expected=None):
        row = session.scalar(select(Revision).order_by(Revision.id.desc()).limit(1))
        if expected is not None and (type(expected) is not int or expected != row.id):
            raise Rejected("Revision conflict")
        return row

    def policy(self):
        with self._lock, self._session() as session:
            # The diagnostics host can pass this callback without exposing a
            # configuration object or any other part of the revision.
            return saved_policy(session)

    @staticmethod
    def _authorize(row, *, write=False):
        # Every reviewed setting in this experiment belongs to Capture.
        if not permits(row.data.get("MCP"), "CAPTURE", write=write):
            raise Rejected("Configuration access denied")

    def read(self, names):
        require_fields(names, self._bounds)
        with self._lock, self._session() as session:
            saved = self._latest(session)
            self._authorize(saved)
            loaded = session.get(Revision, int(session.get(State, "CONFIG_ID").value))

            def describe(row):
                safe = project(row.data, self._bounds)
                return {"revision": row.id, "values": {name: safe[name] for name in names}}

            return {"saved": describe(saved), "fixture_loaded": describe(loaded),
                    "effective_runtime": None}

    def _diff(self, row, patch):
        require_fields(patch, self._bounds)
        before = project(row.data, self._bounds)
        after = validate({**before, **patch}, changed=patch, bounds=self._bounds)
        if self._bounds:
            project(apply_patch(row.data, {k: after[k] for k in patch}), self._bounds)
        diff = {k: {"before": before[k], "after": after[k]} for k in sorted(patch)
                if before[k] != after[k]}
        if not diff:
            raise Rejected("No change")
        return diff

    def prepare(self, expected_revision, patch, *, undo=None):
        with self._lock, self._session() as session:
            row = self._latest(session, expected_revision)
            self._authorize(row, write=True)
            if undo is not None:
                revision, name = undo
                require_fields([name], self._bounds)
                original = self._changes.get(revision, {}).get(name)
                if not original or any(name in fields for i, fields in self._changes.items()
                                       if i > revision):
                    raise Rejected("Change unavailable or superseded")
                if project(row.data, self._bounds)[name] != original["after"]:
                    raise Rejected("Revision conflict")
                patch = {name: original["before"]}
            diff = self._diff(row, patch)
            self._pending = {"proposal_id": secrets.token_hex(16), "expected_revision": row.id,
                             "rollback_of": undo[0] if undo else None, "diff": diff}
            self._expires = time.monotonic() + 300
            self._approved = False
            return deepcopy(self._pending)

    def _current(self):
        if not self._pending or time.monotonic() >= self._expires:
            raise Rejected("No current proposal")
        return self._pending

    def review(self):
        """Trusted host only. Display this authoritative diff outside the model."""
        with self._lock:
            return deepcopy(self._current())

    def approve(self, reviewed):
        """Explicit host action. Neither an MCP tool nor an argument to commit."""
        with self._lock:
            if json.dumps(self._current(), sort_keys=True) != json.dumps(reviewed, sort_keys=True):
                raise Rejected("Review mismatch")
            self._approved = True

    def commit(self, proposal_id, expected_revision):
        with self._lock, self._session() as session:
            proposal = self._current()
            if not self._approved or proposal_id != proposal["proposal_id"]:
                raise Rejected("Matching approval required")
            if expected_revision != proposal["expected_revision"]:
                raise Rejected("Revision conflict")
            self._pending = None
            self._approved = False
            # Reserve the SQLite writer before checking the approved revision.
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            row = self._latest(session, expected_revision)
            self._authorize(row, write=True)
            patch = {k: change["after"] for k, change in proposal["diff"].items()}
            if self._diff(row, patch) != proposal["diff"]:
                raise Rejected("Review mismatch")
            note = "Approved fixture rollback" if proposal["rollback_of"] else "Approved fixture change"
            loaded = int(session.get(State, "CONFIG_ID").value)
            revision = self._save(session, row, patch, note)
            self._changes[revision] = proposal["diff"]
            return {"saved_revision": revision, "fixture_loaded_revision": loaded,
                    "changed": sorted(patch), "runtime_applied": False}


class _ConfigServer(MCPServer):
    """No listener or transport launcher. The trusted harness uses call_tool only."""

    allowed = {
        "discover_settings": set(), "read_settings": {"names"},
        "prepare_change": {"expected_revision", "patch"},
        "prepare_rollback": {"expected_revision", "change_revision", "name"},
        "commit_proposal": {"expected_revision", "proposal_id"},
    }

    def __init__(self, workspace):
        super().__init__("indi-allsky-fixture-settings")
        self._workspace = workspace

    def _permitted(self, name):
        if name not in self.allowed:
            return False
        try:
            return permits(self._workspace.policy(), "CAPTURE",
                           write=name not in ("discover_settings", "read_settings"))
        except Exception:
            return False

    async def list_tools(self):
        return [tool for tool in await super().list_tools() if self._permitted(tool.name)]

    def run(self, *args, **kwargs):
        raise RuntimeError("In-process fixtures only")

    async def call_tool(self, name, arguments, context=None):
        if name not in self.allowed or type(arguments) is not dict or arguments.keys() != self.allowed[name]:
            raise ToolError("Unsupported configuration request")
        try:
            if not self._permitted(name):
                raise Rejected("Configuration access denied")
            return await super().call_tool(name, arguments, context)
        except Exception as exc:
            # Only deliberately public messages, never raw SDK/ORM error text.
            reason = exc if isinstance(exc, Rejected) else exc.__cause__
            message = str(reason) if isinstance(reason, Rejected) else "Invalid configuration request"
        raise ToolError(message)


def create_config_server(workspace: FixtureWorkspace):
    server = _ConfigServer(workspace)

    @server.tool()
    def discover_settings() -> dict[str, object]:
        """List approved settings, choices and groups for this build."""
        result = discover(workspace._bounds)
        can_write = permits(workspace.policy(), "CAPTURE", write=True)
        for field in result["settings"].values():
            field["writable"] = can_write and field.get("writable", True)
        return result

    @server.tool()
    def read_settings(names: list[StrictStr]) -> dict[str, object]:
        """Read selected saved and simulated loaded settings. No live telemetry."""
        if len(names) > len(CAPTURE_FIELDS):
            raise Rejected("Too many fields")
        return workspace.read(names)

    @server.tool()
    def prepare_change(expected_revision: StrictInt, patch: dict[str, object]) -> dict[str, object]:
        """Replace the pending proposal with a validated diff for external approval."""
        return workspace.prepare(expected_revision, patch)

    @server.tool()
    def prepare_rollback(expected_revision: StrictInt, change_revision: StrictInt,
                         name: StrictStr) -> dict[str, object]:
        """Prepare an inverse change to one unsuperseded field. Requires fresh approval."""
        return workspace.prepare(expected_revision, {}, undo=(change_revision, name))

    @server.tool()
    def commit_proposal(expected_revision: StrictInt, proposal_id: StrictStr) -> dict[str, object]:
        """Consume one approved proposal and save a fixture revision without applying it."""
        return workspace.commit(proposal_id, expected_revision)

    return server
