"""Authenticated WebUI only. The stdio process has no approval or save endpoint."""
import time
from cryptography.fernet import Fernet
from flask import current_app, g, jsonify, request, session
from passlib.hash import argon2
from .misc import check_rate_limit
from flask_login import current_user, login_fresh

from ..config import IndiAllSkyConfig, app as config_app
from ..mcp_policy import admin, direct, saved_policy
from ..mcp.proposals import CaptureSettings, audit_note, canonical, digest
from ..mcp.setting_schema import Rejected
from ..mcp.native_fields import apply as apply_patch, path
from . import db
from .models import IndiAllSkyDbConfigTable as Revision, IndiAllSkyDbUserTable as User


class GuardedConfig(IndiAllSkyConfig):
    """Stop before the native revision insert if anything else would change."""

    def store(self, proposal, actor, *, client=None):
        """Caller holds the write lock and has verified the exact proposal."""
        if self.config_id != proposal["expected_revision"]:
            raise Rejected("Revision conflict")
        patch = {k: item["after"] for k, item in proposal["diff"].items()}
        row = db.session.get(Revision, self.config_id, populate_existing=True)
        self._changed_paths = {path(k)[:2] for k in patch}
        self.expected = apply_patch(row.data, patch)
        self.encrypted = row.encrypted
        self.config = apply_patch(self.config, patch)
        note = audit_note(proposal)
        if client:
            if client not in ("allsky-mcp", "indi-mcp-ro"):
                raise Rejected("Invalid peer")
            note += " client=" + client
        self.save(actor, note)

    def _setConfigEntry(self, config, user_entry, note, encrypted):
        # Native saves normalize legacy charts. Capture may not migrate them.
        from ..charts import migrate_chart_configuration
        if "CHARTS" in self.expected and canonical(config.get("CHARTS")) == canonical(
                migrate_chart_configuration(self.expected)):
            config["CHARTS"] = self.expected["CHARTS"]

        # Compare encrypted fields
        # by content and retain their exact original representation on equality.
        if encrypted:
            cipher = Fernet(config_app.config["PASSWORD_KEY"].encode())
            # Mixed historical rows can hold plaintext under encryption mode.
            # Prove equivalent content before retaining the original columns.
            for group, fields in self.expected.items():
                if isinstance(fields, dict):
                    for key, value in fields.items():
                        if not key.endswith("_E") or config[group].get(key) == value:
                            continue
                        if not value and fields.get(key[:-2]):
                            if cipher.decrypt(config[group][key].encode()).decode() == fields[key[:-2]]:
                                config[group][key] = value
                                config[group][key[:-2]] = fields[key[:-2]]
                        if value:
                            if cipher.decrypt(config[group][key].encode()) == cipher.decrypt(value.encode()):
                                config[group][key] = value
        if encrypted != self.encrypted or canonical(config) != canonical(self.expected):
            raise Rejected("Unexpected configuration drift")
        return super()._setConfigEntry(config, user_entry, note, encrypted)


def review():
    if not admin(current_user, current_app.config['LOGIN_DISABLED']) or not login_fresh():
        return jsonify(error="Sign in again as administrator"), 403
    if not getattr(g, "csrf_valid", False):
        return jsonify(error="CSRF_REQUIRED"), 403
    if not request.content_length or request.content_length > 16384:
        return jsonify(error="Invalid proposal size"), 400

    cfg = None
    pending = session.pop("mcp_review", None)
    try:
        body = request.get_json()
        password = body.pop("operator_password", None)
        if set(body) != {"action", "proposal"} or body["action"] not in ("preview", "approve"):
            raise Rejected
        proposal = body["proposal"]
        approving = body["action"] == "approve"
        actor_id = current_user.id
        if db.engine.dialect.name != "sqlite":
            raise Rejected
        if approving:
            if not pending or pending[0] != actor_id or time.time() >= pending[2]:
                raise Rejected
            if (not current_app.config.get("LOCAL_AUTH_ENABLE", True)
                    or not isinstance(password, str) or not 0 < len(password) <= 1024
                    or not check_rate_limit(f"login:ip:{request.remote_addr or 'unknown'}")
                    or not check_rate_limit(f"login:user:{current_user.username}")
                    or not argon2.verify(password, current_user.password)):
                return jsonify(error="OPERATOR_REQUIRED"), 403
            verified_hash = current_user.password
        connection = db.session.connection()
        connection.exec_driver_sql("BEGIN IMMEDIATE" if approving else "BEGIN")
        actor = db.session.get(User, actor_id, populate_existing=True)
        if not actor or not admin(actor, current_app.config['LOGIN_DISABLED']):
            raise Rejected
        if approving and actor.password != verified_hash:
            raise Rejected
        if direct(saved_policy(db.session)):
            raise Rejected
        settings = CaptureSettings(connection.connection.driver_connection,
                                   proposal["camera_id"], write=True)
        proposal = settings.verify(proposal)
        fingerprint = digest(proposal)
        if not approving:
            session["mcp_review"] = [actor_id, fingerprint, time.time() + 300]
            return jsonify(proposal=proposal, expires_in=300)
        if not pending or pending[:2] != [actor_id, fingerprint] or time.time() >= pending[2]:
            raise Rejected

        cfg = GuardedConfig()
        cfg.store(proposal, actor.username)
        return jsonify(saved_revision=cfg.config_id, changed=sorted(proposal["diff"]), runtime_applied=False)
    except Exception:
        if cfg is not None and getattr(cfg, "_commit_attempted", False):
            # Rollback cannot undo a successful COMMIT. Never suggest retry.
            return jsonify(error="CHECK_SAVED_REVISION", runtime_applied=False), 503
        # No ORM, validation or credential details in a WebUI response.
        return jsonify(error="Review refused. Check permissions, revision and exact diff."), 409
    finally:
        db.session.rollback()
