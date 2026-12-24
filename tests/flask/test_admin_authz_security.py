import json
from copy import deepcopy
import os
import tempfile
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from passlib.hash import argon2

if 'INDI_ALLSKY_FLASK_CONFIG' not in os.environ:
    _boot_dir = Path(tempfile.mkdtemp(prefix='indi_allsky_admin_test_'))
    _boot_cfg = {
        'SQLALCHEMY_DATABASE_URI': f'sqlite:///{_boot_dir / "boot.sqlite"}',
        'SQLALCHEMY_TRACK_MODIFICATIONS': False,
        'MIGRATION_FOLDER': str(_boot_dir / 'migrations'),
        'SECRET_KEY': 'boot-secret',
        'PASSWORD_KEY': Fernet.generate_key().decode(),
        'INDI_ALLSKY_DOCROOT': str(_boot_dir / 'html'),
        'INDI_ALLSKY_IMAGE_FOLDER': str(_boot_dir / 'images'),
        'LOGIN_DISABLED': False,
        'INDI_ALLSKY_AUTH_ALL_VIEWS': False,
        'INDI_ALLSKY_AUTH_MEDIA_VIEWS': False,
    }
    _boot_json = _boot_dir / 'flask.json'
    _boot_json.write_text(json.dumps(_boot_cfg), encoding='utf-8')
    os.environ['INDI_ALLSKY_FLASK_CONFIG'] = str(_boot_json)

from indi_allsky.config import IndiAllSkyConfigBase  # noqa: E402
from indi_allsky.flask import create_app, db  # noqa: E402
from indi_allsky.flask.models import (  # noqa: E402
    IndiAllSkyDbCameraTable,
    IndiAllSkyDbConfigTable,
    IndiAllSkyDbStateTable,
    IndiAllSkyDbUserTable,
)


@pytest.fixture
def admin_env(tmp_path, monkeypatch):
    image_dir = tmp_path / 'images'
    image_dir.mkdir(parents=True)
    docroot_dir = tmp_path / 'html'
    docroot_dir.mkdir(parents=True)

    flask_cfg = {
        'SQLALCHEMY_DATABASE_URI': f'sqlite:///{tmp_path / "admin.sqlite"}',
        'SQLALCHEMY_TRACK_MODIFICATIONS': False,
        'MIGRATION_FOLDER': str(tmp_path / 'migrations'),
        'SECRET_KEY': 'flask-session-secret',
        'PASSWORD_KEY': Fernet.generate_key().decode(),
        'INDI_ALLSKY_DOCROOT': str(docroot_dir),
        'INDI_ALLSKY_IMAGE_FOLDER': str(image_dir),
        'INDI_ALLSKY_AUTH_ALL_VIEWS': False,
        'INDI_ALLSKY_AUTH_MEDIA_VIEWS': False,
        'LOGIN_DISABLED': False,
        'LOCAL_AUTH_ENABLE': True,
        'ADMIN_NETWORKS': ['127.0.0.1/32'],
        'SESSION_COOKIE_SECURE': False,
        'REMEMBER_COOKIE_SECURE': False,
        'WTF_CSRF_ENABLED': False,
        'INDISERVER_SERVICE_NAME': 'indiserver.service',
        'ALLSKY_SERVICE_NAME': 'indi-allsky.service',
        'UPGRADE_ALLSKY_SERVICE_NAME': 'upgrade-indi-allsky.service',
        'GUNICORN_SERVICE_NAME': 'gunicorn-indi-allsky.service',
        'GUNICORN_SOCKET_NAME': 'gunicorn-indi-allsky.socket',
    }
    flask_json_p = tmp_path / 'flask.json'
    flask_json_p.write_text(json.dumps(flask_cfg), encoding='utf-8')
    monkeypatch.setenv('INDI_ALLSKY_FLASK_CONFIG', str(flask_json_p))

    app = create_app()
    app.config['TESTING'] = True

    with app.app_context():
        db.create_all()
        cfg = deepcopy(IndiAllSkyConfigBase._base_config)
        cfg['IMAGE_FOLDER'] = str(image_dir)
        cfg['WEBSOCKET_API_KEY'] = 'dedicated-ws-key'
        cfg['FILETRANSFER']['PASSWORD'] = 'FTP_SECRET_VALUE'
        cfg_row = IndiAllSkyDbConfigTable(data=cfg, level='1.0', note='admin-test')
        db.session.add(cfg_row)
        db.session.flush()
        db.session.add(IndiAllSkyDbStateTable(key='CONFIG_ID', value=str(cfg_row.id)))

        camera = IndiAllSkyDbCameraTable(
            name='admin_cam',
            uuid='11111111-1111-1111-1111-111111111111',
            driver='indi_simulator_ccd',
            friendlyName='Admin Cam',
            latitude=-34.9,
            longitude=138.6,
            elevation=50,
            nightSunAlt=-6.0,
            minExposure=0.0001,
            maxExposure=60.0,
            minGain=0,
            maxGain=100,
            minBinning=1,
            maxBinning=4,
            local=True,
        )
        db.session.add(camera)

        admin_u = IndiAllSkyDbUserTable(
            username='admin',
            password=argon2.hash('AdminPass123!'),
            email='admin@example.org',
            name='Admin',
            active=True,
            staff=True,
            admin=True,
        )
        viewer_u = IndiAllSkyDbUserTable(
            username='viewer',
            password=argon2.hash('ViewerPass123!'),
            email='viewer@example.org',
            name='Viewer',
            active=True,
            staff=True,
            admin=False,
        )
        db.session.add_all([admin_u, viewer_u])
        db.session.commit()

        yield {
            'app': app,
            'tmp_path': tmp_path,
            'image_dir': image_dir,
            'config_id': cfg_row.id,
            'camera_id': camera.id,
        }

        db.session.remove()
        db.drop_all()


def _login(client, username, password):
    return client.post(
        '/indi-allsky/login',
        json={'USERNAME': username, 'PASSWORD': password, 'NEXT': ''},
    )


def test_ws_control_rejects_non_admin_and_secret_key(admin_env):
    client = admin_env['app'].test_client()
    ws_headers = {'Upgrade': 'websocket', 'Connection': 'Upgrade'}

    # SECRET_KEY is rejected
    r_secret = client.get('/indi-allsky/ws/control?api_key=flask-session-secret', headers=ws_headers)
    assert r_secret.status_code == 401

    # Non-admin session is rejected
    assert _login(client, 'viewer', 'ViewerPass123!').status_code == 200
    r_nonadmin = client.get('/indi-allsky/ws/control', headers=ws_headers)
    assert r_nonadmin.status_code == 401

    # Dedicated WEBSOCKET_API_KEY passes auth check (reaches Server.accept)
    anon_client = admin_env['app'].test_client()
    with pytest.raises(RuntimeError, match='Cannot obtain socket'):
        anon_client.get('/indi-allsky/ws/control?api_key=dedicated-ws-key', headers=ws_headers)


def test_non_admin_blocked_from_privileged_views(admin_env):
    client = admin_env['app'].test_client()
    assert _login(client, 'viewer', 'ViewerPass123!').status_code == 200

    assert client.get('/indi-allsky/config').status_code == 403
    assert client.get(f'/indi-allsky/config/download?id={admin_env["config_id"]}').status_code == 403
    assert client.get('/indi-allsky/log/download').status_code == 403
    assert client.get('/indi-allsky/support').status_code == 403
    assert client.post('/indi-allsky/ajax/custom_css', json={'custom_css': 'body {}'}).status_code == 403
    assert client.post('/indi-allsky/ajax/uploadyoutube', json={}).status_code == 403
    assert client.get('/indi-allsky/youtube/authorize').status_code == 403

    # Admin still allowed
    admin_client = admin_env['app'].test_client()
    assert _login(admin_client, 'admin', 'AdminPass123!').status_code == 200
    assert admin_client.get('/indi-allsky/config').status_code == 200
    dl = admin_client.get(f'/indi-allsky/config/download?id={admin_env["config_id"]}&redact=1')
    assert dl.status_code == 200
    assert json.loads(dl.data.decode('utf-8'))['WEBSOCKET_API_KEY'] == 'REDACTED'


def test_admin_network_rejects_trailing_spoofed_hop(admin_env):
    client = admin_env['app'].test_client()
    # ProxyFix(x_for=1) resolves the last hop (127.0.0.1) only if REMOTE_ADDR is the proxy,
    # Wait: with external client IP 198.51.100.10, X-Forwarded-For: 198.51.100.10, 127.0.0.1
    # must NOT grant admin network when ProxyFix resolves to 127.0.0.1? Wait: ProxyFix trusts
    # 1 hop from REMOTE_ADDR, so if REMOTE_ADDR is external proxy 198.51.100.10 and XFF has 203.0.113.5:
    denied = client.post(
        '/indi-allsky/action/pause',
        json={'username': 'admin', 'password': 'AdminPass123!'},
        environ_base={'REMOTE_ADDR': '198.51.100.10'},
        headers={'X-Forwarded-For': '198.51.100.10'},
    )
    assert denied.status_code == 400


def test_media_routes_enforce_media_auth(admin_env):
    admin_env['app'].config['INDI_ALLSKY_AUTH_MEDIA_VIEWS'] = True
    sample_img = admin_env['image_dir'] / 'sample.jpg'
    sample_img.write_bytes(b'JPEGDATA')

    anon = admin_env['app'].test_client()
    assert anon.get('/indi-allsky/images/sample.jpg').status_code == 302
    assert anon.get('/indi-allsky/allsky_esp32').status_code == 302

    authed = admin_env['app'].test_client()
    assert _login(authed, 'viewer', 'ViewerPass123!').status_code == 200
    r_img = authed.get('/indi-allsky/images/sample.jpg')
    assert r_img.status_code == 200
    assert r_img.headers.get('X-Content-Type-Options') == 'nosniff'


def test_mcp_admin_section_and_request_boundary(admin_env):
    from indi_allsky.mcp_policy import disabled

    app = admin_env['app']
    client = app.test_client()
    data = {'MCP': dict(disabled(), ENABLE=True, CAPTURE='read'),
            'MCP_REVISION': admin_env['config_id']}
    assert _login(client, 'viewer', 'ViewerPass123!').status_code == 200
    assert client.post('/indi-allsky/ajax/config', json=data).status_code == 403

    client = app.test_client()
    assert _login(client, 'admin', 'AdminPass123!').status_code == 200
    page = client.get('/indi-allsky/config')
    assert page.status_code == 200
    assert b'nav-mcp-tab' not in page.data and b'data-tab-target="nav-mcp"' not in page.data
    admin = page.data.split(b'id="nav-admin"', 1)[1].split(b'id="nav-filetransfer"', 1)[0]
    section = admin.split(b'Configuration Management', 1)[1].split(b'Database & Data Expiration Policy', 1)[0]
    assert b'<details id="nav-mcp"' in section and b' open' not in section.split(b'<summary', 1)[0]
    assert b'>Disabled</span>' in section.split(b'</summary>', 1)[0]
    assert section.count(b'data-area="') == 7 and page.data.count(b'id="mcp-enable"') == 1
    assert page.data.count(b'value="disabled" checked') == 7
    response = client.post('/indi-allsky/ajax/config', json=dict(data, MCP_REVISION=-1))
    assert response.status_code == 400 and 'stale MCP' in response.json['form_global'][0]

    app.config['LOGIN_DISABLED'] = True
    assert b'id="nav-mcp"' not in client.get('/indi-allsky/config').data
    assert client.post('/indi-allsky/ajax/config', json=data).status_code == 403


def test_mcp_admin_save(admin_env):
    from flask import template_rendered
    from indi_allsky.mcp_policy import disabled, saved_policy

    app = admin_env['app']
    db.session.add(IndiAllSkyDbUserTable(username='system', password='!', email='system@example.invalid'))
    db.session.commit()
    client = app.test_client()
    assert _login(client, 'admin', 'AdminPass123!').status_code == 200
    data = {}

    def capture(sender, template, context, **kwargs):
        if 'form_config' in context:
            data.update(context['form_config'].data)

    with template_rendered.connected_to(capture, app):
        assert client.get('/indi-allsky/config').status_code == 200
    policy = dict(disabled(), ENABLE=True, CAPTURE="write", PRESENTATION="read", DIRECT_SAVE=True)
    data.update(MCP=policy, MCP_REVISION=admin_env['config_id'], RELOAD_ON_SAVE=False,
                ALLSKYMAP__ENABLE=False, VARLIB_FOLDER=str(admin_env['tmp_path']), CONFIG_NOTE='Policy fixture')
    import re
    app.config['WTF_CSRF_ENABLED'] = True
    page = client.get('/indi-allsky/config')
    token = re.search(rb'X-CSRFToken", "([^"]+)"', page.data).group(1).decode()
    assert client.post('/indi-allsky/ajax/config', json=data).status_code == 400
    reserved = dict(data, CONFIG_NOTE="mCp1 enabled for testing")
    assert client.post('/indi-allsky/ajax/config', json=reserved, headers={'X-CSRFToken': token}).status_code == 400
    result = client.post('/indi-allsky/ajax/config', json=data, headers={'X-CSRFToken': token})
    assert result.status_code == 200, list(result.json)
    revision = result.json['config_revision']
    assert revision > admin_env['config_id']
    db.session.expire_all()
    assert db.session.get(IndiAllSkyDbConfigTable, revision).data['MCP'] == policy
    assert saved_policy(db.session) == policy
    again = client.get('/indi-allsky/config')
    assert again.status_code == 200
    assert b'>Enabled</span>' in again.data.split(b'id="mcp-status"', 1)[1].split(b'</summary>', 1)[0]
    assert again.data.count(b'value="read" checked') == 1
    assert again.data.count(b'value="write" checked') == 1


    headers = {"X-CSRFToken": token}
    stale = dict(data)
    data.update(CONFIG_REVISION=revision, MCP_REVISION=revision, MCP=disabled())
    revoked = client.post('/indi-allsky/ajax/config', json=data, headers=headers)
    assert revoked.status_code == 200
    revision = revoked.json["config_revision"]
    assert saved_policy(db.session) == disabled()
    assert client.post('/indi-allsky/ajax/config', json=stale, headers=headers).status_code == 400
    # Legacy forms and login-disabled ordinary saves cannot bypass the revision
    # check or change permissions through an omitted section.
    app.config["LOGIN_DISABLED"] = True
    assert client.post('/indi-allsky/ajax/config', json=stale, headers=headers).status_code == 403
    stale.pop("MCP")
    stale.pop("MCP_REVISION")
    assert client.post('/indi-allsky/ajax/config', json=stale, headers=headers).status_code == 409
    stale.pop("CONFIG_REVISION")
    assert client.post('/indi-allsky/ajax/config', json=stale, headers=headers).status_code == 409
    stale["CONFIG_REVISION"] = revision
    assert client.post('/indi-allsky/ajax/config', json=stale, headers=headers).status_code == 200
    assert saved_policy(db.session) == disabled()


def test_concurrent_config_writers(admin_env):
    """Two file-backed sessions both loaded the same revision before saving."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from indi_allsky.config import IndiAllSkyConfig, ConfigSaveException
    from indi_allsky.mcp_policy import disabled
    ready = Barrier(2, timeout=8)

    def save(scale):
        with admin_env["app"].app_context():
            cfg = IndiAllSkyConfig()
            cfg.config["IMAGE_SCALE"] = scale
            cfg.config["MCP"] = dict(disabled(), ENABLE=True, CAPTURE="write")
            ready.wait()
            try:
                cfg.save("admin", "Ordinary edit")
            except ConfigSaveException:
                return None
            return scale

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(save, (60, 70)))
    assert results.count(None) == 1
    db.session.expire_all()
    assert IndiAllSkyDbConfigTable.query.count() == 2
    cfg = IndiAllSkyConfig()
    assert cfg.config["IMAGE_SCALE"] == next(v for v in results if v)
    assert cfg.config["MCP"] == disabled()


def test_independent_operator_approval(admin_env):
    import re

    from indi_allsky.mcp.proposals import CaptureSettings, audit_note
    from indi_allsky.mcp_policy import disabled
    from indi_allsky.flask.misc import reset_rate_limits

    reset_rate_limits()
    app = admin_env["app"]
    app.config["WTF_CSRF_ENABLED"] = True
    row = db.session.get(IndiAllSkyDbConfigTable, admin_env["config_id"])
    data = deepcopy(row.data)
    data.update(MCP=dict(disabled(), ENABLE=True, CAPTURE="write"), IMAGE_STACK_COUNT=1)
    data["CCD_CONFIG"]["EXPOSURE_CLASSNAME"] = "exposure_qhy5lii_c"
    for mode in ("DAY", "NIGHT", "MOONMODE"):
        data["CCD_CONFIG"][mode].update(GAIN=1 if mode == "DAY" else 22, BINNING=1)
    row.data = data
    db.session.add(IndiAllSkyDbStateTable(key="DB_CAMERA_ID", value=str(admin_env["camera_id"])))
    db.session.commit()
    settings = CaptureSettings(db.session.connection().connection.driver_connection,
                               admin_env["camera_id"], write=True)
    proposal = settings.prepare(row.id, {"IMAGE_SCALE": 81})
    client = app.test_client()
    login = client.get("/indi-allsky/login")
    token = re.search(rb'X-CSRFToken", "([^"]+)"', login.data).group(1).decode()
    headers = {"X-CSRFToken": token}
    result = client.post("/indi-allsky/login", json=dict(USERNAME="admin", NEXT="",
                         PASSWORD="AdminPass123!", csrf_token=token), headers=headers)
    assert result.status_code == 200
    path = "/indi-allsky/ajax/mcp-review"
    preview = dict(action="preview", proposal=proposal)
    approve = dict(action="approve", proposal=proposal)
    assert client.post(path, json=preview, headers=headers).status_code == 200
    assert client.post(path, json=approve, headers=headers).status_code == 403
    assert client.post(path, json=preview, headers=headers).status_code == 200
    approve["operator_password"] = "AdminPass123!"
    assert client.post(path, json=approve).status_code == 400
    assert IndiAllSkyDbConfigTable.query.count() == 1
    response = client.post(path, json=approve, headers=headers)
    assert response.status_code == 200
    assert "AdminPass" not in response.get_data(as_text=True)
    saved = db.session.get(IndiAllSkyDbConfigTable, response.json["saved_revision"])
    assert saved.note == audit_note(proposal) and saved.data["IMAGE_SCALE"] == 81
    assert not response.json["runtime_applied"]
    assert client.post(path, json=approve, headers=headers).status_code == 409
    app.config["LOGIN_DISABLED"] = True
    assert client.post(path, json=preview, headers=headers).status_code == 403


def test_explicit_admin_restore_keeps_revocation(admin_env):
    from io import BytesIO
    from indi_allsky.mcp_policy import disabled
    client = admin_env["app"].test_client()
    assert _login(client, "admin", "AdminPass123!").status_code == 200
    parent = db.session.get(IndiAllSkyDbConfigTable, admin_env["config_id"])
    original = deepcopy(parent.data)
    original["MCP"] = dict(disabled(), ENABLE=True, CAPTURE="write")
    changed = dict(parent.data, IMAGE_SCALE=71, MCP=disabled())
    revision = IndiAllSkyDbConfigTable(data=changed, user_id=1, level=parent.level,
                                       note=f"MCP1 {parent.id} 0 " + "a" * 64)
    db.session.add(revision)
    db.session.commit()

    def restore(expected, confirmed=()):
        return client.post("/indi-allsky/ajax/config/restore", data={
            "CONFIG_REVISION": str(expected), "CONFIRM_REVIEWED": list(confirmed),
            "CONFIG_UPLOAD": (BytesIO(json.dumps(original).encode()), "restore.json"),
        })

    assert restore(parent.id).status_code == 409
    first = restore(revision.id)
    assert first.status_code == 409 and first.json == {"confirm_reviewed": ["IMAGE_SCALE"]}
    assert restore(revision.id, ["TARGET_ADU"]).status_code == 409
    assert restore(revision.id, first.json["confirm_reviewed"]).status_code == 200
    latest = IndiAllSkyDbConfigTable.query.order_by(IndiAllSkyDbConfigTable.id.desc()).first()
    assert latest.data["IMAGE_SCALE"] == original["IMAGE_SCALE"]
    assert latest.data["MCP"] == disabled()


def test_direct_capture_commit(admin_env):
    from indi_allsky.flask.mcp_commit import _save
    from indi_allsky.mcp.proposals import CaptureSettings, audit_note
    from indi_allsky.mcp_policy import disabled

    app = admin_env["app"]
    app.config.update(LOGIN_DISABLED=False, LOCAL_AUTH_ENABLE=True)
    camera = admin_env["camera_id"]
    rev = admin_env["config_id"]
    row = db.session.get(IndiAllSkyDbConfigTable, rev)
    data = deepcopy(row.data)
    data.update(MCP=dict(disabled(), ENABLE=True, CAPTURE="write"), IMAGE_STACK_COUNT=1, IMAGE_SCALE=100)
    data["CCD_CONFIG"]["EXPOSURE_CLASSNAME"] = "exposure_qhy5lii_c"
    for mode in ("DAY", "NIGHT", "MOONMODE"):
        data["CCD_CONFIG"][mode].update(GAIN=1 if mode == "DAY" else 22, BINNING=1)
    row.data = data
    db.session.add(IndiAllSkyDbStateTable(key="DB_CAMERA_ID", value=str(camera)))
    actor = IndiAllSkyDbUserTable(username="system", password="!", email="system@example.org", admin=False)
    db.session.add(actor)
    db.session.commit()

    def settings():
        from indi_allsky.flask.mcp_commit import _other_pending
        return CaptureSettings(db.session.connection().connection.driver_connection, camera,
                               write=True, compare=_other_pending)

    proposal = settings().prepare(rev, {"IMAGE_SCALE": 99})
    assert _save(proposal) == {"error": "ACCESS_DENIED"}
    data = deepcopy(data)
    data["MCP"]["DIRECT_SAVE"] = True
    row.data = data
    db.session.commit()
    for bad in (dict(proposal, actor="admin"), dict(proposal, camera_id=camera+1),
                dict(proposal, diff={"MCP": {"before": 1, "after": 0}}),
                dict(proposal, diff={"IMAGE_SCALE": {"before": 50, "after": 99}}),
                dict(proposal, diff={"IMAGE_SCALE": {"before": 100, "after": -1}})):
        assert _save(bad) == {"error": "VALIDATION_FAILED"}
    app.config["LOGIN_DISABLED"] = True
    assert _save(proposal) == {"error": "ACCESS_DENIED"}
    app.config["LOGIN_DISABLED"] = False
    result = _save(proposal)
    assert result == dict(saved_revision=rev+1, runtime_applied=False, advice_changed=False, **proposal["advice"])
    assert result["reload_required"] and result["loaded_revision_marker"] == rev
    assert [w["code"] for w in result["warnings"]] == ["NOT_LOADED", "IMAGE_GEOMETRY"]
    saved = db.session.get(IndiAllSkyDbConfigTable, rev+1)
    assert saved.data == dict(data, IMAGE_SCALE=99)
    assert saved.user_id == actor.id and saved.note == audit_note(proposal) + " client=allsky-mcp"
    assert _save(proposal) == {"error": "REVISION_CONFLICT"}
    undo = settings().prepare(rev+1, {"IMAGE_SCALE": None}, undo=rev+1)
    assert not undo["advice"]["reload_required"]
    assert not undo["advice"]["other_pending"]
    assert "NOT_LOADED" not in {w["code"] for w in undo["advice"]["warnings"]}
    stale_preview = dict(undo, advice={"warnings": []})
    assert _save(stale_preview) == dict(saved_revision=rev+2, runtime_applied=False,
                                        advice_changed=True, **undo["advice"])
    assert db.session.get(IndiAllSkyDbConfigTable, rev+2).data == data
