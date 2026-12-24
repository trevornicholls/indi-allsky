"""Authenticated WebUI only. The stdio process has no approval or save endpoint."""
import time
from cryptography.fernet import Fernet
from flask import current_app, jsonify, request, session
from flask_login import current_user, login_fresh

from ..config import IndiAllSkyConfig, app as config_app
from ..mcp_policy import admin
from ..mcp.proposals import CaptureSettings, audit_note, canonical, digest
from ..mcp.setting_schema import Rejected, apply_patch
from . import db
from .models import IndiAllSkyDbConfigTable as Revision, IndiAllSkyDbUserTable as User


class GuardedConfig(IndiAllSkyConfig):
    """Stop before the native revision insert if anything else would change."""

    def _setConfigEntry(self, config, user_entry, note, encrypted):
        # Compare encrypted fields
        # by content and retain their exact original representation on equality.
        if encrypted:
            cipher = Fernet(config_app.config["PASSWORD_KEY"].encode())
            for group, fields in self.expected.items():
                if isinstance(fields, dict):
                    for key, value in fields.items():
                        if key.endswith("_E") and value:
                            if cipher.decrypt(config[group][key].encode()) == cipher.decrypt(value.encode()):
                                config[group][key] = value
        if encrypted != self.encrypted or canonical(config) != canonical(self.expected):
            raise Rejected("Unexpected configuration drift")
        return super()._setConfigEntry(config, user_entry, note, encrypted)


def review():
    if not admin(current_user, current_app.config['LOGIN_DISABLED']) or not login_fresh():
        return jsonify(error="Sign in again as administrator"), 403
    if not request.content_length or request.content_length > 16384:
        return jsonify(error="Invalid proposal size"), 400

    pending = session.pop("mcp_review", None)
    try:
        body = request.get_json()
        if set(body) != {"action", "proposal"} or body["action"] not in ("preview", "approve"):
            raise Rejected
        proposal = body["proposal"]
        approving = body["action"] == "approve"
        actor_id = current_user.id
        if db.engine.dialect.name != "sqlite":
            raise Rejected
        connection = db.session.connection()
        connection.exec_driver_sql("BEGIN IMMEDIATE" if approving else "BEGIN")
        actor = db.session.get(User, actor_id, populate_existing=True)
        if not actor or not admin(actor, current_app.config['LOGIN_DISABLED']):
            raise Rejected
        settings = CaptureSettings(connection.connection.driver_connection,
                                   proposal["camera_id"], write=True)
        proposal = settings.verify(proposal)
        patch = {key: item["after"] for key, item in proposal["diff"].items()}
        fingerprint = digest(proposal)
        if not approving:
            session["mcp_review"] = [actor_id, fingerprint, time.time() + 300]
            return jsonify(proposal=proposal, expires_in=300)
        if not pending or pending[:2] != [actor_id, fingerprint] or time.time() >= pending[2]:
            raise Rejected

        # Compare before the native insert. Loading encrypted values can mutate
        # nested in-memory dictionaries, so copy the stored representation first.
        row = db.session.get(Revision, settings.revision, populate_existing=True)
        expected = apply_patch(row.data, patch)
        cfg = GuardedConfig()
        if cfg.config_id != settings.revision:
            raise Rejected
        cfg.expected = expected
        cfg.encrypted = row.encrypted
        cfg.config = apply_patch(cfg.config, patch)
        saved = cfg.save(actor.username, audit_note(proposal))
        return jsonify(saved_revision=saved.id, changed=sorted(patch), runtime_applied=False)
    except Exception:
        # No ORM, validation or credential details in a WebUI response.
        return jsonify(error="Review refused. Check permissions, revision and exact diff."), 409
    finally:
        db.session.rollback()
