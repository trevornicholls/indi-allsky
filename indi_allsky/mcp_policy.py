"""Shared policy vocabulary. Importing this must not require the optional MCP SDK."""

import re


# Canonical native audit format. LIKE is case insensitive on SQLite.
AUDIT_NOTE = re.compile(r"MCP1 ([1-9][0-9]*) (0|[1-9][0-9]*) ([0-9a-f]{64})(?: client=(?:allsky-mcp|indi-mcp-ro))?")


def reserved_note(note):
    return bool(re.match(r"^MCP1(?:\s|$)", note.lstrip(), re.IGNORECASE))


AREAS = {
    "CAPTURE": "Capture & image processing",
    "PRESENTATION": "Presentation & derived media",
    "ADMIN": "Installation & administration",
    "STORAGE": "Storage & synchronisation",
    "TELEMETRY": "Telemetry & device integration",
    "SHARING": "Public sharing",
    "TRACKING": "Sky object tracking",
}
NEW_READ_AREAS = frozenset({"ADMIN", "STORAGE", "TELEMETRY", "SHARING", "TRACKING"})
LEVELS = {"disabled": "Disabled", "read": "Read", "write": "Read+Write"}


def disabled():
    return {"ENABLE": False, **dict.fromkeys(AREAS, "disabled")}


def valid(policy):
    return (type(policy) is dict and policy.keys() - {"DIRECT_SAVE", "AREA_READ_V1"} == disabled().keys()
            and type(policy.get("DIRECT_SAVE", False)) is bool
            and type(policy.get("AREA_READ_V1", False)) is bool
            and type(policy["ENABLE"]) is bool
            and all(type(policy[a]) is str and policy[a] in LEVELS for a in AREAS))


def permits(policy, area, *, write=False):
    if not valid(policy) or not policy["ENABLE"] or area not in AREAS:
        return False
    # Frozen ceiling for the original policy format. New tools alone must
    # never activate dormant grants. Future areas need fresh, versioned consent.
    if area in NEW_READ_AREAS:
        return not write and policy.get("AREA_READ_V1") is True and policy[area] == "read"
    if area == "PRESENTATION":
        return not write and policy[area] in ("read", "write")
    if area != "CAPTURE":
        return False
    return policy[area] == "write" or (not write and policy[area] == "read")


def panel_policy(policy):
    """Only supported grants survive a new Admin save. Legacy writes become Read."""
    result = disabled()
    if valid(policy):
        result["ENABLE"] = policy["ENABLE"]
        for area in ("CAPTURE", "PRESENTATION"):
            if policy[area] in ("read", "write"):
                result[area] = "read"
        for area in NEW_READ_AREAS:
            if policy.get("AREA_READ_V1") and policy[area] == "read":
                result.update(AREA_READ_V1=True)
                result[area] = "read"
        if policy["CAPTURE"] == "write" and policy.get("DIRECT_SAVE"):
            result.update(CAPTURE="write", DIRECT_SAVE=True)
    return result


def direct(policy):
    # Missing on all older installations, including the original write trial.
    return permits(policy, "CAPTURE", write=True) and policy.get("DIRECT_SAVE") is True


def saved_policy(session):
    """Trusted application host only. Project the policy, never the full payload."""
    from sqlalchemy import select
    from .flask.models import IndiAllSkyDbConfigTable as Revision

    return session.scalar(select(Revision.data["MCP"]).order_by(
        Revision.createDate.desc(), Revision.id.desc()).limit(1))


def admin(user, login_disabled):
    return (not login_disabled and user.is_authenticated and user.is_active
            and getattr(user, "is_admin", False) is True)


def submission(data, allowed, revision):
    """The regular Config POST can omit this section, but cannot partially set it."""
    if type(data) is not dict:
        raise ValueError
    keys = {key for key in data if key.upper().startswith("MCP")}
    if not keys:
        return None
    if not allowed:
        raise PermissionError
    if (keys != {"MCP", "MCP_REVISION"} or type(data["MCP_REVISION"]) is not int
            or data["MCP_REVISION"] != revision or not valid(data["MCP"])):
        raise ValueError
    policy = data["MCP"]
    if policy != panel_policy(policy):
        raise ValueError
    return policy.copy()
