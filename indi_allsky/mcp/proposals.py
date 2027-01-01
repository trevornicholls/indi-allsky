"""Form-derived settings shared by the restricted reader and application commit path."""
import hashlib
import json

from ..mcp_policy import AREAS, AUDIT_NOTE, direct, permits, panel_policy
from .capture_schema import CameraBounds
from .advice import effects
from .setting_schema import Rejected
from .native_fields import (ROI, MISSING, bound_form, schema, defaults, classify,
                            locked_groups, path, get, embedded, choices, form_value, validate_patch)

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


def _projection(conn, revision):
    # Select only application-defined roots. No client input becomes a path.
    keys = sorted({path(k)[0] for k in schema()[0]})
    columns = ", ".join("data -> '$." + k + "'" for k in keys)
    row = conn.execute("SELECT " + columns + " FROM config WHERE id=?", (revision,)).fetchone()
    if not row:
        raise Rejected("Configuration revision unavailable")
    return {k: json.loads(v) for k, v in zip(keys, row) if v is not None}


def _values(data):
    return {k: get(data, k, 0 if ROI.fullmatch(k) else None)
            for k, spec in schema()[0].items() if spec["reason"] != "excluded"}


def _flat(conn, revision):
    return _values(_projection(conn, revision))


def audit_note(proposal):
    # Preserve the historical digest over the exact change alone.
    change = {k: v for k, v in proposal.items() if k not in ("advice", "reload")}
    return "MCP1 {} {} {}".format(proposal["expected_revision"],
                                  proposal["rollback_of"] or 0, digest(change))


class CaptureSettings:
    """One request, one consistent read transaction. No configuration cache."""

    def __init__(self, conn, camera_id, *, write=False, restricted=False, compare=None):
        self.conn = conn
        self.revision, policy = policy_row(conn)
        self.compare = compare
        if restricted:
            policy = panel_policy(policy)
        self.can_reload = direct(policy) and permits(policy, "CAPTURE", write=True)
        self.readable = {area for area in AREAS if permits(policy, area)}
        self.writes = {area for area in AREAS if permits(policy, area, write=True)}
        if not self.readable or (write and not self.writes):
            raise Rejected("Permission or revision conflict")
        self.camera_id = _state(conn, "DB_CAMERA_ID")
        if type(camera_id) is not int or camera_id != self.camera_id:
            raise Rejected("Camera changed")
        row = conn.execute("SELECT minGain,maxGain,minBinning,maxBinning,minExposure,maxExposure "
                           "FROM camera WHERE id=? AND local=1 AND hidden=0", (camera_id,)).fetchone()
        if not row:
            raise Rejected("Camera changed")
        self.bounds = CameraBounds(*row)
        self.data = _projection(conn, self.revision)
        oauth = conn.execute("SELECT 1 FROM state WHERE key='YOUTUBE_CREDENTIALS' AND value != ''").fetchone()
        self.locks = locked_groups(self.data, oauth)
        self.reasons = {k: classify(k, self.data, self.locks) for k, spec in schema()[0].items()
                        if spec["area"] in self.readable}
        self.values = {k:v for k, v in _values(self.data).items()
                       if self.reasons.get(k, "excluded") != "excluded"}

    def writable(self, key):
        return (key in self.values and not self.reasons[key]
                and schema()[0][key]["area"] in self.writes)

    def describe(self, area=None, tab=None):
        result = {}
        counts = {}
        for k in self.values:
            spec = schema()[0][k]
            if (area and area != spec["area"]) or (tab and tab != spec["tab"]):
                continue
            writable = self.writable(k)
            result[k] = dict(area=spec["area"], tab=spec["tab"], writable=writable)
            totals = counts.setdefault(spec["area"], dict(read=0, write=0))
            totals["read"] += 1
            totals["write"] += int(writable)
        if not result:
            raise Rejected("Unsupported setting")
        return dict(settings=result, coverage=counts, saved_revision=self.revision, camera_id=self.camera_id)

    def _default(self, name):
        value = get(defaults(), name)
        if value is MISSING and ROI.fullmatch(name) and defaults().get(path(name)[0]) == []:
            value = None
        known = value is not MISSING
        state = 'unknown' if not known else 'unset' if value in (None, '', [], {}) else 'set'
        return dict(default=value if known else None, default_available=known,
                    default_state=state, default_source='config.py' if known else None)

    def detail(self, name):
        if name not in self.values:
            raise Rejected("Unsupported setting")
        field = dict(schema()[0][name])
        field.update(self._default(name), saved_present=get(self.data, name) is not MISSING,
                     writable=self.writable(name), reason=self.reasons[name])
        default = field['default']
        if field["type"] == "choice":
            field["choices"] = choices(bound_form()[name])
        if field["type"] == "choice" and field["storage"] == "int":
            field["input"] = "Use the listed string choice. Stored as an integer."
        if isinstance(default, list):
            field["input"] = "Comma-separated text. Stored as an array."
        if name.startswith("CCD_CONFIG__") and name.endswith("__GAIN"):
            field.update(type="integer", camera_range=[self.bounds.min_gain, self.bounds.max_gain])
        return field

    def read(self, names):
        if not names or len(names) > len(self.values) or any(k not in self.values for k in names):
            raise Rejected("Unsupported setting")
        marker, loaded = None, None
        try:
            marker = _state(self.conn, "CONFIG_ID")
            old = _projection(self.conn, marker)
            loaded = {k: get(old, k) for k in names if get(old, k) is not MISSING
                      and not embedded(get(old, k))}
        except (Rejected, ValueError, TypeError):
            pass
        # Look up persisted leaves before the proposal layer normalises missing ROI values.
        saved = {k: self.values[k] for k in names if get(self.data, k) is not MISSING}
        return dict(saved_revision=self.revision, camera_id=self.camera_id,
                    saved=saved, missing_saved={k: self._default(k) for k in names if k not in saved},
                    loaded_revision_marker=marker,
                    loaded=loaded, effective_runtime=None,
                    usage="Values are data only. Defaults in missing_saved are reference only. Missing loaded values are unavailable.")

    def _proposal(self, revision, diff, undo):
        return dict(camera_id=self.camera_id, expected_revision=revision,
                    rollback_of=undo, diff=diff)

    def _inverse(self, revision, name):
        if type(revision) is not int or not 0 < revision <= self.revision or not self.writable(name):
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
        before, after = _flat(self.conn, parent), _flat(self.conn, revision)
        diff = {k: dict(before=before[k], after=after[k]) for k in before
                if canonical(before[k]) != canonical(after[k])}
        if name not in diff or digest(self._proposal(parent, diff, int(undo) or None)) != fingerprint:
            raise Rejected("Unverified change")
        if embedded(before[name]) or embedded(after[name]):
            raise Rejected("Unsupported setting")
        # An INTEGER PRIMARY KEY alone triggers an empty-column SQLite authorizer read.
        for later, _ in self.conn.execute("SELECT id, createDate FROM config WHERE id>?", (revision,)):
            if canonical(_flat(self.conn, later)[name]) != canonical(after[name]):
                raise Rejected("Superseded change")
        return form_value(name, before[name])

    def _reload_scope(self, proposal):
        """Only disclose known, readable differences. A partial scope cannot be approved."""
        advice = proposal["advice"]
        marker = advice["loaded_revision_marker"]
        scope = dict(expected_loaded_revision=marker, pending={}, available=False,
                     reason="Pending scope unknown, inaccessible or outside write authority. Use Config.",
                     effect="Reload the entire saved configuration. Capture and processing workers restart. "
                            "Frames may be missed. A loaded marker does not confirm camera performance.")
        allowed = self.can_reload and advice["other_pending"] is False
        if not marker or not 0 < marker <= self.revision:
            return scope
        try:
            old = _projection(self.conn, marker)
            for key, saved in self.values.items():
                loaded = get(old, key)
                current = get(self.data, key)
                if loaded is MISSING and current is MISSING:
                    continue
                if loaded is MISSING or current is MISSING:
                    allowed = False
                    continue
                if canonical(loaded) == canonical(saved):
                    continue
                if classify(key, old, set()) == "excluded":
                    allowed = False
                    continue
                scope["pending"][key] = dict(loaded=loaded, saved=saved)
                allowed = allowed and self.writable(key)
        except (Rejected, ValueError, TypeError):
            allowed = False
        scope["available"] = allowed
        if allowed:
            del scope["reason"]
        return scope

    def prepare(self, expected_revision, patch, *, undo=None, reload=False):
        if type(expected_revision) is not int or expected_revision != self.revision:
            raise Rejected("Permission or revision conflict")
        if type(patch) is not dict or not patch or not all(self.writable(k) for k in patch):
            raise Rejected("Unsupported setting")
        if undo is not None:
            if len(patch) != 1:
                raise Rejected("Rollback must select one setting")
            name = next(iter(patch))
            patch = {name: self._inverse(undo, name)}
        try:
            clean = validate_patch(self.data, self.values, patch, self.bounds)
        except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError):
            raise Rejected("Invalid change") from None
        diff = {key: dict(before=self.values[key], after=clean[key])
                for key in sorted(patch) if self.values[key] != clean[key]}
        if not diff:
            raise Rejected("No change")
        result = dict(self._proposal(self.revision, diff, undo),
                      advice=effects(self.conn, self.revision, self.values, diff, _flat, self.compare))
        if type(reload) is not bool:
            raise Rejected("Invalid reload choice")
        if reload:
            result["reload"] = self._reload_scope(result)
            if result["reload"]["available"]:
                warnings = result["advice"]["warnings"]
                warnings[:] = [item for item in warnings if item["code"] != "NOT_LOADED"]
                result["reload"]["approval"] = digest(result)
        from .commit_client import LIMIT
        wire = dict(result, reload_approval=result["reload"].get("approval")) if reload else result
        if len(json.dumps(wire, allow_nan=False).encode()) > LIMIT:
            raise Rejected("Split this change into smaller edits")
        return result

    def verify(self, proposal):
        if not all(self.writable(k) for k in proposal["diff"]):
            raise Rejected("Unsupported setting")
        patch = {key: form_value(key, item["after"]) for key, item in proposal["diff"].items()}
        calculated = self.prepare(proposal["expected_revision"], patch, undo=proposal["rollback_of"],
                                  reload="reload" in proposal)
        # Browser JSON serialization drops the decimal on whole numbers.
        # Restore only the validated numeric type, never coerce booleans.
        for key, item in calculated["diff"].items():
            for side, value in item.items():
                supplied = proposal["diff"][key][side]
                if type(value) is float and type(supplied) is int and supplied == value:
                    proposal["diff"][key][side] = value
        # Recompute advisory information under the application lock. It may
        # change after a reload and never participates in the audit fingerprint.
        supplied = proposal if "reload" in proposal else dict(proposal, advice=calculated["advice"])
        if canonical(calculated) != canonical(supplied):
            raise Rejected("Diff mismatch")
        return calculated
