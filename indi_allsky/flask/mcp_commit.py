"""One application-side commit per systemd-accepted Unix connection. No HTTP route."""
import json
import os
import pwd
import socket
import struct
from flask import current_app

from . import db
from .mcp_review import GuardedConfig, config_app
from ..mcp.commit_client import LIMIT
from ..mcp.proposals import CaptureSettings, policy_row
from ..mcp_policy import direct
from ..mcp.native_fields import schema, path, classify
from ..mcp_policy import panel_policy, permits


class _ForComparison(GuardedConfig):
    """Load one stored revision through the native defaults and decryption path."""

    def __init__(self, revision):
        self.revision = revision
        super().__init__()

    def _getConfigEntry(self):
        return super()._getConfigEntry(self.revision)

    def unreviewed(self, omit):
        data = self.config
        data.pop("MCP", None)
        for name in omit:
            parts = path(name)
            if any(isinstance(k, int) for k in parts):
                continue
            target = data
            for key in parts[:-1]:
                target = target.get(key, {})
            target.pop(parts[-1], None)
            if name == "IMAGE_FILE_COMPRESSION__JPG":
                target.pop("jpeg", None)
        tags = data["YOUTUBE"].get("TAGS")
        if isinstance(tags, list):
            data["YOUTUBE"]["TAGS"] = set(tags)
        return dict(data)


def _other_pending(current, loaded):
    # Never return decrypted data, key names or exception details.
    try:
        a, b = _ForComparison(current), _ForComparison(loaded)
        policy = panel_policy(a.config.get("MCP"))
        omit = [k for k, spec in schema()[0].items() if permits(policy, spec["area"])
                and classify(k, a.config, set()) != "excluded"]
        return a.unreviewed(omit) != b.unreviewed(omit)
    except Exception:
        return None


def _preview(request):
    """Compare only the actual head and loaded marker in one read snapshot."""
    try:
        if (current_app.config.get("LOGIN_DISABLED", True) or db.engine.dialect.name != "sqlite"
                or not current_app.config.get("LOCAL_AUTH_ENABLE", False)
                or set(request) != {"compare_revision", "loaded_revision"}
                or any(type(v) is not int for v in request.values())):
            return None
        connection = db.session.connection()
        connection.exec_driver_sql("BEGIN")
        raw = connection.connection.driver_connection
        revision, policy = policy_row(raw)
        loaded = int(raw.execute("SELECT value FROM state WHERE key='CONFIG_ID'").fetchone()[0])
        if (direct(policy) and 0 < loaded < revision and revision == request["compare_revision"]
                and loaded == request["loaded_revision"]):
            return _other_pending(revision, loaded)
    except Exception:
        return None
    finally:
        db.session.rollback()


def _save(proposal, client="allsky-mcp"):
    cfg = None
    try:
        if (current_app.config.get("LOGIN_DISABLED", True) or db.engine.dialect.name != "sqlite"
                or not current_app.config.get("LOCAL_AUTH_ENABLE", False)):
            return {"error": "ACCESS_DENIED"}
        connection = db.session.connection()
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        raw = connection.connection.driver_connection
        revision, policy = policy_row(raw)
        if not direct(policy):
            return {"error": "ACCESS_DENIED"}
        if proposal["expected_revision"] != revision:
            return {"error": "REVISION_CONFLICT"}
        settings = CaptureSettings(raw, proposal["camera_id"], write=True, restricted=True, compare=_other_pending)
        preview = proposal.get("advice")
        proposal = settings.verify(proposal)
        advice = proposal["advice"]
        cfg = GuardedConfig()
        cfg.store(proposal, "system", client=client)
        return dict(saved_revision=cfg.config_id, runtime_applied=False,
                    advice_changed=preview != advice, **advice)
    except Exception:
        if getattr(cfg, "_commit_attempted", False):
            return {"error": "CHECK_SAVED_REVISION"}
        return {"error": "VALIDATION_FAILED"}
    finally:
        db.session.rollback()


def handle(sock):
    sock.settimeout(5)
    result = {"error": "ACCESS_DENIED"}
    _, uid, _ = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                   struct.calcsize("3i")))
    client = None
    for account in ("allsky-mcp", "indi-mcp-ro"):
        try:
            if uid != 0 and uid == pwd.getpwnam(account).pw_uid:
                client = account
                break
        except KeyError:
            continue
    if client:
        with sock.makefile("rb") as stream:
            body = stream.read(LIMIT + 1)
        if len(body) <= LIMIT:
            try:
                proposal = json.loads(body)
            except (ValueError, RecursionError):
                result = {"error": "VALIDATION_FAILED"}
            else:
                with config_app.app_context():
                    if isinstance(proposal, dict) and "compare_revision" in proposal:
                        result = {"other_pending": _preview(proposal)}
                    else:
                        result = _save(proposal, client)
    sock.sendall(json.dumps(result).encode())


if __name__ == "__main__":
    if os.geteuid() != pwd.getpwnam("indi-allsky").pw_uid:
        raise SystemExit(1)
    with socket.socket(fileno=0) as peer:
        if peer.family != socket.AF_UNIX:
            raise SystemExit(1)
        handle(peer)
