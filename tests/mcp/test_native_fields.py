"""Working specification v0.4. Isolated native revision fixture, no transport."""
from copy import deepcopy
import json
import pytest

from indi_allsky.config import app, db, IndiAllSkyConfigBase, IndiAllSkyConfig
from indi_allsky.flask.mcp_commit import _save
from indi_allsky.mcp.config_experiment import Revision, _revision
from indi_allsky.mcp.native_fields import schema, defaults, apply, bound_form, choices
from indi_allsky.mcp.proposals import CaptureSettings, Rejected
from indi_allsky.mcp.reference import explain
from indi_allsky.mcp_policy import AREAS, submission
from tests.mcp.test_capture_schema import encrypted


def current():
    return CaptureSettings(db.session.connection().connection.driver_connection, 1, restricted=True)


@pytest.fixture
def fixture(encrypted, monkeypatch):
    monkeypatch.setitem(app.config, 'LOGIN_DISABLED', False)
    monkeypatch.setitem(app.config, 'LOCAL_AUTH_ENABLE', True)
    with app.app_context():
        row = db.session.get(Revision, 1)
        data = deepcopy(row.data)
        data['MCP'] = dict.fromkeys(AREAS, 'write') | dict(ENABLE=True, DIRECT_SAVE=True, AREA_READ_V1=True)
        assert submission(dict(MCP=data['MCP'], MCP_REVISION=1), True, 1) == data['MCP']
        row.data = data
        db.session.commit()
        yield data


def test_classify_and_explain(fixture):
    fields, form, secrets = schema()
    assert set(fields) == {f.name for f in form()}
    view = current()
    assert set(view.describe()['coverage']) == set(AREAS)
    for f in bound_form():
        name = f.name
        spec = fields[name]
        assert spec["tab"] and spec["area"] in AREAS
        if name not in view.values:
            assert view.reasons[name] == 'excluded'
        else:
            assert view.writable(name) or view.reasons[name]
            if spec["type"] == 'choice':
                assert choices(f)
    for key, expected in [('EXPOSURE_PERIOD', 15.0), ('IMAGE_SCALE', 100)]:
        assert key in view.read([key])['loaded']
        result = explain(key, view)
        assert result['entry'] and result['schema']['default'] == defaults()[key] == expected
        assert result['schema']['default'] == IndiAllSkyConfigBase._base_config[key]
    assert not view.values.keys() & secrets


def test_sharing_map_shortcut_matches_config_tab(fixture):
    from pathlib import Path
    fields, _, _ = schema()
    templates = Path(__file__).resolve().parents[2] / 'indi_allsky/flask/templates'
    config = (templates / 'config.html').read_text()
    names = {k for k in current().values if k.startswith('ALLSKYTEAM_MAP__')}
    assert names
    for name in names:
        assert fields[name]['area'] == 'SHARING'
        assert f'id="nav-{fields[name]["tab"]}-tab"' in config


def test_complete_explanations_are_literal(fixture):
    view = current()
    for key in ('DAYTIME_CAPTURE', 'DAYTIME_CAPTURE_SAVE', 'STARTRAILS_TIMELAPSE'):
        assert schema()[0][key]['area'] == 'CAPTURE'
    for name in view.values:
        result = explain(name, view)
        assert 'related' not in result
        assert all(schema()[0][key]['tab'] == result['schema']['tab'] for key in result['same_tab'])
        assert not any(token in json.dumps(result) for token in ('{{', '{%', '{#', 'form_config.')), name


def test_nested_presence_is_independent_of_default(fixture):
    row = db.session.get(Revision, 1)
    data = deepcopy(fixture)
    del data['CCD_CONFIG']['NIGHT']['GAIN']
    data['CCD_CONFIG']['DAY']['GAIN'] = 0
    data['CCD_CONFIG']['MOONMODE']['GAIN'] = None
    row.data = data
    db.session.commit()
    view = current()
    keys = ['CCD_CONFIG__' + mode + '__GAIN' for mode in ('NIGHT', 'DAY', 'MOONMODE')]
    result = view.read(keys)
    assert result['saved'] == {keys[1]: 0, keys[2]: None}
    assert list(result['missing_saved']) == keys[:1]
    assert result['missing_saved'][keys[0]]['default'] == 100.0
    for key in keys:
        field = explain(key, view)['schema']
        assert field['saved_present'] == (key in result['saved'])
        assert field['default_state'] == 'set'


def test_native_layouts_and_sources(fixture):
    view = current()
    def info(key):
        return explain(key, view)
    def help_for(key):
        return schema()[0][key]['help']
    assert help_for('ALLSKYTEAM_MAP__ENABLE').startswith('Allows registration')
    assert 'Last temp' not in help_for('DEW_HEATER__TEMP_USER_VAR_SLOT')
    assert 'dew point' in help_for('DEW_HEATER__TEMP_USER_VAR_SLOT')
    assert 'I²C' in help_for('TEMP_SENSOR__Z_I2C_ADDRESS')
    assert 'Sensor B' in help_for('TEMP_SENSOR__B_LABEL')
    assert help_for('IMAGE_STRETCH__MODE1_GAMMA') == 'Default 3.0.'
    assert '2.25' in help_for('IMAGE_STRETCH__MODE1_STDDEVS')
    assert 'synthetic star' in help_for('DETECT_STARS_METHOD')
    assert 'Detection Mask' in help_for('SQM_ROI_Y1')
    assert 'Detection Mask' in help_for('ADU_ROI_X1')
    assert 'Night gain' in info('CCD_CONFIG__NIGHT__GAIN')['explanation']
    assert 'Night binning' in help_for('CCD_CONFIG__NIGHT__BINNING')
    assert info('CCD_CONFIG__DAY__GAIN')['explanation'] == 'Day gain or ISO'
    assert 'QHY' in info('CCD_CONFIG__DAY__GAIN')['local_note']
    auto = info('CCD_EXPOSURE_DEF')
    assert '15 minutes' in auto['explanation'] and '0.01 s' in auto['explanation']
    assert '0.5 s' in auto['local_note']
    assert auto['bundled_wiki'] == dict(page=auto['page'], version=auto['version'])
    assert auto['wiki_url'].endswith('/wiki/Configuration-Reference')


def test_installed_help_and_default_provenance(fixture, monkeypatch):
    from indi_allsky.mcp import reference
    view = current()
    assert 'GITHUB_LINK_BASE' not in view.values
    with pytest.raises(Rejected):
        explain('GITHUB_LINK_BASE', view)
    assert explain('CFA_PATTERN', view)['schema']['default_state'] == 'unset'
    assert explain('CCD_EXPOSURE_MIN', view)['schema']['default_state'] == 'set'
    assert explain('DETECT_STARS', view)['explanation'].startswith('Detect stars in each frame.')
    monkeypatch.delitem(defaults(), 'IMAGE_SCALE')
    monkeypatch.setattr(reference, '__version__', 'another-version')
    result = explain('IMAGE_SCALE', view)
    assert result['schema']['default_state'] == 'unknown'
    assert not result['schema']['default_available']
    assert result['wiki_url'] is result['entry'] is None
    assert result['version'] == 'another-version'
    assert result['explanation_source'] == 'installed Config'


def test_secrets_and_overlay(fixture, tmp_path):
    data = deepcopy(fixture)
    for i, key in enumerate(sorted(schema()[2])):
        if key.endswith('_E') or key == 'GLOBAL_MAP_ID':
            continue
        data = apply(data, {key: 'MCPv04_Sentinel_47z_' + str(i)})
    data['ALLSKYMAP']['API_KEY'] = ''
    data['IMAGE_OVERLAY'].update(A_PASSWORD='MCPv04_Sentinel_47z_overlay', A_PASSWORD_E='')
    data['ALLSKYTEAM_MAP']['WEBSITE_URL'] = 'https://user:MCPv04_Sentinel_47z_uri@example.invalid/'
    flag = tmp_path / 'invoked'
    script = tmp_path / 'exec'
    script.write_text('#!/bin/sh\ntouch ' + str(flag))
    script.chmod(0o700)
    data['CCD_TEMP_SCRIPT'] = str(script)
    db.session.get(Revision, 1).data = data
    db.session.commit()
    assert IndiAllSkyConfig().config['IMAGE_OVERLAY']['A_PASSWORD'] == 'MCPv04_Sentinel_47z_overlay'
    v = current()
    for k in ['GLOBAL_MAP_ID', 'ALLSKYMAP__API_KEY', 'ALLSKYTEAM_MAP__WEBSITE_URL', 'MCP']:
        with pytest.raises(Rejected) as error:
            v.read([k])
        assert 'MCPv04_Sentinel_47z' not in str(error.value)
    for k in ['CCD_TEMP_SCRIPT', 'ENCRYPT_PASSWORDS', 'IMAGE_OVERLAY__A_URL', 'ALLSKYMAP__API_URL',
              'FILETRANSFER__HOST', 'S3UPLOAD__ENDPOINT_URL', 'ADSB__CERT_BYPASS', 'DEVICE__MQTT_HOST',
              'PYCURL_CAMERA__URL', 'SYNCAPI__BASEURL', 'MQTTPUBLISH__TLS']:
        assert not v.writable(k)
        with pytest.raises(Rejected):
            v.prepare(1, {k: 'x'})
    change = v.prepare(1, {'IMAGE_SCALE': 99})
    assert _save(change, 'indi-mcp-ro')['saved_revision'] == 2
    saved = db.session.get(Revision, 2)
    assert saved.data == dict(data, IMAGE_SCALE=99)
    assert 'MCPv04_Sentinel_47z' not in json.dumps([saved.note, v.describe(), v.read(list(v.values)), change])
    assert not flag.exists()


def test_strict_and_combinations(fixture):
    v = current()
    for patch in [{'IMAGE_SCALE':99.1}, {'IMAGE_SCALE':True}, {'IMAGE_FLIP_H':'false'},
                  {'EXPOSURE_PERIOD':'9'}, {'EXPOSURE_PERIOD':float('nan')}, {'EXPOSURE_PERIOD':float('inf')},
                  {'IMAGE_SCALE':-3}, {'CCD_EXPOSURE_MAX':16}, {'CCD_EXPOSURE_MIN':12, 'CCD_EXPOSURE_MAX':10},
                  {'IMAGE_BORDER__TOP':1,'IMAGE_BORDER__BOTTOM':2}, {'DETECT_STARS_METHOD':'invented'},
                  {'IMAGE_OVERLAY__A_URL':'https://host.invalid/?access_token=MCPv04_Sentinel_47z'}]:
        with pytest.raises(Rejected):
            v.prepare(1, patch)
    row = db.session.get(Revision, 1)
    row.data = dict(row.data, CLAHE_GRIDSIZE=-100)
    db.session.commit()
    assert _save(current().prepare(1, {'IMAGE_SCALE':99}))['saved_revision'] == 2


def test_types_and_selective_rollback(fixture):
    patch = dict(EXPOSURE_PERIOD=18.75, IMAGE_FLIP_H=not fixture['IMAGE_FLIP_H'],
                 DETECT_STARS_METHOD='sep' if fixture['DETECT_STARS_METHOD'] != 'sep' else 'template',
                 LOCATION_NAME='Observatory', IMAGE_BORDER__COLOR='11,22,33')
    v = current()
    proposal = v.prepare(1, patch)
    assert set(proposal['diff']) == patch.keys()
    assert proposal['diff']['IMAGE_BORDER__COLOR']['after'] == [11,22,33]
    altered = deepcopy(proposal)
    altered['diff']['LOCATION_NAME']['before'] = 'changed'
    assert _save(altered)['error'] == 'VALIDATION_FAILED'
    assert _save(proposal, 'indi-mcp-ro')['runtime_applied'] is False
    assert _save(proposal)['error'] == 'REVISION_CONFLICT'
    row = db.session.get(Revision, 2)
    assert row.note.endswith('client=indi-mcp-ro')
    assert row.data == apply(fixture, {k:v['after'] for k,v in proposal['diff'].items()})
    later = dict(row.data, IMAGE_SCALE=91)
    db.session.add(_revision(later, 'later', True))
    db.session.commit()
    revert = current().prepare(3, {'IMAGE_BORDER__COLOR':None}, undo=2)
    assert _save(revert)['saved_revision'] == 4
    assert current().read(['IMAGE_SCALE'])['loaded_revision_marker'] == 1
    assert db.session.get(Revision, 4).data == apply(later, {'IMAGE_BORDER__COLOR':fixture['IMAGE_BORDER']['COLOR']})


def test_new_credential_and_revocation(fixture):
    name = 'FILETRANSFER__HOST'
    proposal = current().prepare(1, {name:'example.invalid'})
    assert _save(proposal)['saved_revision'] == 2
    stale = current().prepare(2, {name:None}, undo=2)
    data = deepcopy(db.session.get(Revision, 2).data)
    data['FILETRANSFER']['PRIVATE_KEY'] = 'MCPv04_Sentinel_47z_key'
    db.session.get(Revision, 2).data = deepcopy(data)
    db.session.commit()
    assert _save(stale)['error'] == 'VALIDATION_FAILED'
    with pytest.raises(Rejected):
        current().prepare(2, {name:None}, undo=2)
    patch = {'IMAGE_SCALE':99,'LOCATION_NAME':'Site'}
    preview = current().prepare(2, patch)
    data['MCP']['ADMIN'] = 'read'
    db.session.get(Revision, 2).data = data
    db.session.commit()
    assert _save(preview)['error'] == 'VALIDATION_FAILED'
    with pytest.raises(Rejected):
        current().prepare(2, patch)


def test_destination_locks(fixture):
    from indi_allsky.mcp.native_fields import locked_groups, classify
    for key, target in [
        ('FILETRANSFER__PRIVATE_KEY','FILETRANSFER__HOST'),
        ('S3UPLOAD__CREDS_FILE','S3UPLOAD__ENDPOINT_URL'),
        ('S3UPLOAD__SECRET_KEY','S3UPLOAD__CERT_BYPASS'),
        ('YOUTUBE__SECRETS_FILE','YOUTUBE__REDIRECT_URI'),
        ('TEMP_SENSOR__MQTT_PASSWORD','TEMP_SENSOR__MQTT_HOST'),
        ('LIBCAMERA__MQTT_PASSWORD','LIBCAMERA__MQTT_TLS'),
        ('SYNCAPI__APIKEY_E','SYNCAPI__CERT_BYPASS'),
        ('ALLSKYMAP__API_KEY_E','ALLSKYMAP__API_URL'),
    ]:
        data = apply(fixture, {key:'MCPv04_Sentinel_47z'})
        assert classify(target, data, locked_groups(data, False))
    assert 'YOUTUBE' in locked_groups(fixture, True)


def test_approval_and_change_conflict(fixture):
    row = db.session.get(Revision, 1)
    data = deepcopy(row.data)
    data['MCP']['CAPTURE'] = 'disabled'
    row.data = data
    db.session.commit()
    assert _save(current().prepare(1, {'LOCATION_NAME':'One'}))['saved_revision'] == 2
    assert _save(current().prepare(2, {'LOCATION_NAME':'Two'}))['saved_revision'] == 3
    with pytest.raises(Rejected, match='Superseded'):
        current().prepare(3, {'LOCATION_NAME':None}, undo=2)
    assert current().read(['LOCATION_NAME'])['loaded_revision_marker'] == 1
