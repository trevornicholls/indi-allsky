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


def _save(proposal):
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
        settings = CaptureSettings(raw, proposal["camera_id"], write=True)
        preview = proposal.get("advice")
        proposal = settings.verify(proposal)
        advice = proposal["advice"]
        cfg = GuardedConfig()
        cfg.store(proposal, "system", client=True)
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
    if uid != 0 and uid == pwd.getpwnam("allsky-mcp").pw_uid:
        with sock.makefile("rb") as stream:
            body = stream.read(LIMIT + 1)
        if len(body) <= LIMIT:
            try:
                proposal = json.loads(body)
            except (ValueError, RecursionError):
                result = {"error": "VALIDATION_FAILED"}
            else:
                with config_app.app_context():
                    result = _save(proposal)
    sock.sendall(json.dumps(result).encode())


if __name__ == "__main__":
    if os.geteuid() != pwd.getpwnam("indi-allsky").pw_uid:
        raise SystemExit(1)
    with socket.socket(fileno=0) as peer:
        if peer.family != socket.AF_UNIX:
            raise SystemExit(1)
        handle(peer)
