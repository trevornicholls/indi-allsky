"""Fixed SQLite projections shared by the read-only host and the WebUI reviewer."""
import hashlib
import json

from ..mcp_policy import AUDIT_NOTE, permits, panel_policy
from ..exposure.qhy5lii_c import limits
from .capture_schema import CameraBounds
from .advice import effects
from .setting_schema import (CAPTURE_FIELDS, Rejected, apply_patch, discover,
                             project, require_fields, validate)

EDITABLE = frozenset(k for k in CAPTURE_FIELDS if not k.endswith("__BINNING"))
# Only program constants become JSON paths. Preserve JSON booleans and nulls.
_KEYS = (*CAPTURE_FIELDS, "CCD_CONFIG__EXPOSURE_CLASSNAME", "IMAGE_STACK_COUNT")
_COLUMNS = ", ".join("data -> '$." + k.replace("__", ".") + "'" for k in _KEYS)
_LATEST = " ORDER BY createDate DESC, id DESC LIMIT 1"


def canonical(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def policy_row(conn):
    row = conn.execute("SELECT id, data -> '$.MCP' FROM config" + _LATEST).fetchone()
    if not row or row[0] != conn.execute("SELECT id, createDate FROM config ORDER BY id DESC LIMIT 1").fetchone()[0]:
        raise Rejected("Ambiguous configuration head")
    return row[0], json.loads(row[1] or "null")


def _state(conn, key):
    return int(conn.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()[0])


def _flat(conn, revision):
    row = conn.execute("SELECT " + _COLUMNS + " FROM config WHERE id=?", (revision,)).fetchone()
    if not row:
        raise Rejected("Configuration revision unavailable")
    return {k: json.loads(v or "null") for k, v in zip(_KEYS, row)}


def _projection(conn, revision):
    result = {}
    for key, value in _flat(conn, revision).items():
        target = result
        *parents, leaf = key.split("__")
        for parent in parents:
            target = target.setdefault(parent, {})
        target[leaf] = value
    return result


def audit_note(proposal):
    # Preserve the historical digest over the exact change alone.
    change = {k: v for k, v in proposal.items() if k != "advice"}
    return "MCP1 {} {} {}".format(proposal["expected_revision"],
                                  proposal["rollback_of"] or 0, digest(change))


class CaptureSettings:
    """One request, one consistent read transaction. No configuration cache."""

    def __init__(self, conn, camera_id, *, write=False, restricted=False, compare=None, read_only=False):
        self.conn = conn
        self.revision, policy = policy_row(conn)
        self.compare = compare
        if restricted:
            policy = panel_policy(policy)
        if (read_only and write) or not permits(policy, "CAPTURE", write=write):
            raise Rejected("Capture permission denied")
        self.writable = not read_only and permits(policy, "CAPTURE", write=True)
        self.camera_id = _state(conn, "DB_CAMERA_ID")
        if type(camera_id) is not int or camera_id != self.camera_id:
            raise Rejected("Camera changed")
        row = conn.execute("SELECT minGain,maxGain,minBinning,maxBinning,minExposure,maxExposure "
                           "FROM camera WHERE id=? AND local=1 AND hidden=0", (camera_id,)).fetchone()
        if not row:
            raise Rejected("Camera changed")
        self.bounds = CameraBounds(*row)
        self.data = _projection(conn, self.revision)
        self.values = project(self.data, self.bounds)

    def describe(self):
        result = discover(self.bounds)
        for key, field in result["settings"].items():
            field["writable"] = self.writable and key in EDITABLE
        result.update(saved_revision=self.revision, camera_id=self.camera_id)
        return result

    def read(self, names):
        require_fields(names, self.bounds)
        if len(names) > len(CAPTURE_FIELDS):
            raise Rejected("Too many settings")
        return {"saved_revision": self.revision, "camera_id": self.camera_id,
                "saved": {name: self.values[name] for name in names},
                "loaded_revision_marker": _state(self.conn, "CONFIG_ID"),
                "effective_runtime": None}

    def _proposal(self, revision, diff, undo):
        return dict(camera_id=self.camera_id, expected_revision=revision,
                    rollback_of=undo, diff=diff)

    def _inverse(self, revision, name):
        if type(revision) is not int or not 0 < revision <= self.revision or name not in EDITABLE:
            raise Rejected("Unsupported rollback")
        row = self.conn.execute(
            "SELECT note FROM config WHERE id=? AND user_id IS NOT NULL AND note LIKE 'MCP1 %'",
            (revision,)).fetchone()
        match = row and AUDIT_NOTE.fullmatch(row[0])
        if not match:
            raise Rejected("No recorded change")
        parent, undo, fingerprint = match.groups()
        parent = int(parent)
        if not 0 < parent < revision:
            raise Rejected("Invalid change history")
        before = project(_projection(self.conn, parent), self.bounds)
        after = project(_projection(self.conn, revision), self.bounds)
        diff = {k: dict(before=before[k], after=after[k]) for k in EDITABLE if before[k] != after[k]}
        if name not in diff or digest(self._proposal(parent, diff, int(undo) or None)) != fingerprint:
            raise Rejected("Unverified change")
        # Refuse even a later edit that was subsequently changed back.
        path = "$." + name.replace("__", ".")
        for (value,) in self.conn.execute("SELECT data -> ? FROM config WHERE id>?", (path, revision)):
            if value is None or canonical(json.loads(value)) != canonical(after[name]):
                raise Rejected("Superseded change")
        return before[name]

    def prepare(self, expected_revision, patch, *, undo=None):
        if not self.writable or type(expected_revision) is not int or expected_revision != self.revision:
            raise Rejected("Permission or revision conflict")
        if type(patch) is not dict or not patch or not patch.keys() <= EDITABLE:
            raise Rejected("Unsupported setting")
        if undo is not None:
            if len(patch) != 1:
                raise Rejected("Rollback must select one setting")
            name = next(iter(patch))
            patch = {name: self._inverse(undo, name)}
        clean = validate({**self.values, **patch}, changed=patch, bounds=self.bounds)
        candidate = apply_patch(self.data, {key: clean[key] for key in patch})
        for mode in ("day", "night", "moon"):
            bounds = limits(candidate, mode, self.bounds.min_exposure, self.bounds.max_exposure)
            minimum = "CCD_EXPOSURE_MIN_DAY" if mode == "day" else "CCD_EXPOSURE_MIN"
            for key in ("CCD_EXPOSURE_MAX", "CCD_EXPOSURE_DEF", minimum):
                if key not in patch or (key != "CCD_EXPOSURE_MAX" and patch[key] == 0):
                    continue
                if not bounds["lo"] <= patch[key] <= bounds["hi"] or clean[key] == 0:
                    raise Rejected("Exposure outside effective bounds")
        project(candidate, self.bounds)
        diff = {key: dict(before=self.values[key], after=clean[key])
                for key in sorted(patch) if self.values[key] != clean[key]}
        if not diff:
            raise Rejected("No change")
        return dict(self._proposal(self.revision, diff, undo),
                    advice=effects(self.conn, self.revision, self.values, diff, _flat, self.compare))

    def verify(self, proposal):
        patch = {key: item["after"] for key, item in proposal["diff"].items()}
        calculated = self.prepare(proposal["expected_revision"], patch, undo=proposal["rollback_of"])
        # Browser JSON serialization drops the decimal on whole numbers.
        # Restore only the validated numeric type, never coerce booleans.
        for key, item in calculated["diff"].items():
            for side, value in item.items():
                supplied = proposal["diff"][key][side]
                if type(value) is float and type(supplied) is int and supplied == value:
                    proposal["diff"][key][side] = value
        # Recompute advisory information under the application lock. It may
        # change after a reload and never participates in the audit fingerprint.
        supplied = dict(proposal, advice=calculated["advice"])
        if canonical(calculated) != canonical(supplied):
            raise Rejected("Diff mismatch")
        return calculated
