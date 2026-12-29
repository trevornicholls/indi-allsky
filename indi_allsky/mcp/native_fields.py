"""Bind native configuration metadata without initializing Flask or probing devices."""
import ast
from html import unescape
from copy import deepcopy
from functools import lru_cache
import json
import math
from pathlib import Path
import re
from urllib.parse import unquote

from wtforms import Form
from wtforms.fields.core import UnboundField

from ..flask.forms import IndiAllskyConfigForm as Native
from ..sensor_slots import SENSOR_DEFAULTS
from .setting_schema import Rejected

ROOT = Path(__file__).resolve().parents[1]
META = {"GITHUB_LINK_BASE", "RELOAD_ON_SAVE", "CONFIG_REVISION", "CONFIG_NOTE", "ADMIN_NETWORKS_FLASK",
        "YOUTUBE__CREDS_STORED", "YOUTUBE__REDIRECT_URI"}
PROTECTED = {"LOCAL_AUTH_ENABLE", "ENCRYPT_PASSWORDS", "WEB_LOCAL_IMAGES_ADMIN",
             "WEB_NONLOCAL_IMAGES", "CAPTURE_PAUSE", "FOCUS_MODE", "CAMERA_INTERFACE",
             "INDI_CONFIG_DEFAULTS", "INDI_CONFIG_DAY", "CCD_CONFIG__EXPOSURE_CLASSNAME",
             "FILETRANSFER__LIBCURL_OPTIONS", "S3UPLOAD__ACL"}
# Native validators with file, process or hardware effects must never be invoked.
UNSAFE = {"SCRIPT", "CCD_TEMP_SCRIPT", "DETECT_MASK", "IMAGE_EXPORT_FOLDER",
          "IMAGE_EXTRA_TEXT", "IMAGE_FOLDER", "LOGO_OVERLAY", "TEXT_PROPERTIES__PIL_FONT_CUSTOM",
          "VARLIB_FOLDER", "WEB_EXTRA_TEXT", "FILETRANSFER__PRIVATE_KEY", "FILETRANSFER__PUBLIC_KEY",
          "S3UPLOAD__CREDS_FILE", "YOUTUBE__SECRETS_FILE"}
EXTRA_SECRETS = {"FILETRANSFER__PRIVATE_KEY", "FILETRANSFER__PUBLIC_KEY", "S3UPLOAD__ACCESS_KEY",
                 "S3UPLOAD__CREDS_FILE", "YOUTUBE__SECRETS_FILE", "GLOBAL_MAP_ID"}
DESTINATION = re.compile(r'^(?:MQTT_|A_)?(?:HOST|PORT|TLS|PROTOCOL|TRANSPORT|CERT_BYPASS|URL|BASEURL|'
                         r'DUMP1090_URL|ENDPOINT_URL|API_URL|CLASSNAME|REGION|BUCKET|NAMESPACE|'
                         r'URL_TEMPLATE|USERNAME|BASE_TOPIC|TOPIC|REDIRECT_URI|REMOTE_.*)$')
ROI = re.compile(r'(ADU_ROI|SQM_ROI|IMAGE_CROP_ROI)_(X1|Y1|X2|Y2)$')
COORDS = ('X1', 'Y1', 'X2', 'Y2')
MISSING = object()


def embedded(value):
    if isinstance(value, (list, dict)):
        value = json.dumps(value)
    if not isinstance(value, str):
        return False
    text = unquote(unquote(value))
    return bool(re.search(r'(?i)(?://|^)[^/\s?#]+:[^/\s?#]*@|://[^/\s?#]*@|-----BEGIN .*PRIVATE KEY|\b(?:basic|bearer)\s+\S+|'
                          r'(?:password|passwd|secret|authorization|token|signature|api[-_]?key|credential|'
                          r'access[-_]?key|cookie|userpwd|client_secret|oauth|\bsig|\bkey|\bauth|\bpwd)["\x27\s]*[:=]|'
                          r'\beyJ[\w-]+\.[\w-]+\.[\w-]+', text))


@lru_cache(maxsize=1)
def defaults():
    # Extract the native literal only. Importing config.py would start a Flask app.
    tree = ast.parse((ROOT / 'config.py').read_text())
    literal = next(n.value.args[0] for n in ast.walk(tree) if isinstance(n, ast.Assign)
                   and getattr(n.targets[0], 'id', '') == '_base_config')
    for node in ast.walk(literal):
        if isinstance(node, ast.Dict):
            for i, key in enumerate(node.keys):
                if key is None:
                    assert isinstance(node.values[i], ast.DictComp)
                    node.keys[i] = ast.Constant('_sensor_defaults')
                    node.values[i] = ast.Constant(None)
                elif key.value == 'MCP':
                    node.values[i] = ast.Constant(None)
    data = ast.literal_eval(literal)
    del data['TEMP_SENSOR']['_sensor_defaults']
    for letter, items in SENSOR_DEFAULTS.items():
        data['TEMP_SENSOR'].update({letter + '_' + k: v for k, v in items.items()})
    return data


def path(name):
    roi = ROI.fullmatch(name)
    if roi:
        return (roi[1], COORDS.index(roi[2]))
    parts = name.split('__')
    if parts[0] == 'FITSHEADERS':
        return ('FITSHEADERS', int(parts[1]), int(parts[2] == 'VAL'))
    if parts[0] == 'IMAGE_FILE_COMPRESSION':
        parts[-1] = parts[-1].lower()
    if name == 'YOUTUBE__TAGS_STR':
        parts[-1] = 'TAGS'
    return tuple(parts)


def get(data, name, missing=MISSING):
    try:
        for part in path(name):
            data = data[part]
        return data
    except (KeyError, IndexError, TypeError):
        return missing


def apply(data, patch):
    result = deepcopy(data)
    for key, value in patch.items():
        *parents, leaf = path(key)
        target = result
        if ROI.fullmatch(key) and not target.get(parents[0]):
            target[parents[0]] = [0] * 4
        for part in parents:
            target = target[part]
        target[leaf] = value
        if key == 'IMAGE_FILE_COMPRESSION__JPG':
            target['jpeg'] = value
    for key in patch:
        roi = ROI.fullmatch(key)
        if roi and not any(result[roi[1]]):
            result[roi[1]] = []
    return result


# Match the control, its toggle label, or an intervening validation placeholder.
_CONTROL = r'{{\s*form_config\.(\w+)\([^{}]*?\)\s*}}'
_LABEL = r'{{\s*form_config\.(\w+)\.label\.text\s*}}</(?:span|label)>'
_HINT = r'<(?:span|p) class="(?![^"]*tracking-widest)[^"]*tw:text-base-content/[45]0[^"]*">((?:(?!</?(?:span|p|div)\b).)*)</(?:span|p)>'
_ERROR = r'<div id="\w+-error"[^>]*>\s*</div>'


def _literal(text):
    # Keep link captions and code examples, but never evaluate a template.
    text = unescape(re.sub(r'<[^>]+>', '', text))
    text = re.sub(r'\s*\([^()]*{{.*?}}[^()]*\)', '', text)
    if any(token in text for token in ('{{', '{%', '{#', '}}', '%}', '#}')):
        return None
    return ' '.join(text.split())[:512] or None


def _config_help(html):
    # Expand only the known sensor-slot substitution, never other Jinja.
    def slots(match):
        body = match[1]
        body = re.sub(r"form_config\['(\w+)' \+ letter \+ '(\w+)'\]", r'form_config.\1{{ letter }}\2', body)
        return ''.join(body.replace('{{ letter }}', letter) for letter in Native.sensor_letters)

    html = re.sub(r'{%\s*for letter in form_config.sensor_letters\s*%}(.*?){%\s*endfor\s*%}',
                  slots, html, flags=re.S)
    result = {}
    for pattern in (_LABEL + r'\s*' + _HINT, _CONTROL + r'\s*' + _HINT):
        for key, text in re.findall(pattern, html, re.S):
            result[key] = _literal(text)
    # In grouped controls an error placeholder ends the previous control.
    for text, key in re.findall(_HINT + r'\s*' + _CONTROL, html, re.S):
        result[key] = _literal(text)
    for key, text in re.findall(_CONTROL + r'\s*' + _ERROR + r'\s*' + _HINT +
                                r'(?!\s*{{\s*form_config\.)', html, re.S):
        result[key] = _literal(text)
    # Coordinate groups share a single hint above or below their grid.
    for root in set(re.findall(r'form_config\.(\w+_ROI)_X1\(', html)):
        start = html.index('form_config.' + root + '_X1(')
        end = html.find('id="' + root + '_Y2-error"', start)
        if end < 0:
            continue
        before = re.search(_HINT + r'\s*</div>(?:\s*<div[^>]*>)+\s*{{\s*$', html[:start], re.S)
        after = re.match(r'[^>]*>(?:\s*</div>)+\s*' + _HINT, html[end:], re.S)
        if before or after:
            hint = _literal((before or after)[1])
            for coord in COORDS:
                result[root + '_' + coord] = hint
    return result


@lru_cache(maxsize=1)
def schema():
    templates = ROOT / 'flask/templates/config'
    groups = ast.literal_eval((templates / 'mcp.html').read_text().split('set groups = ', 1)[1].split('%}', 1)[0].strip())
    tabs = {}
    help_text = {}
    for area, (_, names) in groups.items():
        for tab in names:
            html = (templates / (tab.replace('-', '_') + '.html')).read_text()
            for include in re.findall(r"include ['\x22]config/([\w]+\.html)", html):
                html += (templates / include).read_text()
            # Visibility conditions can reference controls owned by another tab.
            html = re.sub(r'{%\s*(?:if|elif)\b.*?%}', '', html, flags=re.S)
            help_text.update(_config_help(html))
            for key in re.findall(r'form_config\.(\w+)', html):
                tabs[key] = (area, tab)

    views = (ROOT / 'flask/views.py').read_text()
    redaction = ast.literal_eval(views.split('redact_dict = ', 1)[1].split('\n    def ', 1)[0].strip())
    secrets = set(EXTRA_SECRETS)
    for key, fields in redaction.items():
        secrets.update((key + '__' + k for k in fields) if isinstance(fields, dict) else [key])
    body = views.split('class AjaxConfigView', 1)[1].split('\nclass ', 1)[0]
    body = '\n'.join(line for line in body.splitlines() if not line.lstrip().startswith('#'))
    conversions = dict((name, kind) for kind, name in re.findall(
        r"(int|float|bool|str)\(request.json(?:\[|\.get\()'(\w+)'", body))
    conversions['IMAGE_ASI676MC_REPAIR__GALLERY_ENABLE'] = 'bool'
    fields = {k: v for k, v in vars(Native).items() if isinstance(v, UnboundField)}
    # Validators reference the native choice tables on their parent form.
    tables = {k: v for k, v in vars(Native).items() if k.endswith('_choices')}
    form = type('SettingsForm', (Form,), {**tables, **fields})
    catalogue = {}
    for field in form():
        key = field.name
        sensor = re.fullmatch(r'TEMP_SENSOR__[A-Z]_.+', key)
        if sensor:
            tabs[key] = ('TELEMETRY', 'sensors')
        if key in META or key == 'LOCAL_AUTH_ENABLE':
            tabs.setdefault(key, ('ADMIN', 'admin'))
        area, tab = tabs[key]
        cls = type(field).__name__
        kind = {'StringField':'text', 'TextAreaField':'text', 'PasswordField':'secret',
                'IntegerField':'integer', 'FloatField':'number', 'BooleanField':'boolean',
                'SelectField':'choice'}[cls]
        if kind == 'secret':
            secrets.add(key)
        if conversions.get(key) == 'int' and kind == 'text':
            kind = 'integer'
        reason = None
        if key in secrets or key in META:
            reason = 'excluded'
        elif (key in PROTECTED or 'EXTRA_OPTIONS' in key or key.startswith('CCD_CONFIG__') and key.endswith('__BINNING')
              or key.endswith('_CLASSNAME') and key != 'IMAGE_STRETCH__CLASSNAME'
              or key in ('IMAGE_ASI676MC_REPAIR__ENABLE', 'INDI_SERVER', 'INDI_PORT')):
            reason = 'Protected control or program'
        elif any(getattr(v, '__name__', '').removesuffix('_validator') in UNSAFE for v in field.validators):
            reason = 'File or executable validation'
        elif (field.render_kw or {}).get('disabled') or (field.render_kw or {}).get('readonly'):
            reason = 'Read-only in Config'
        elif key not in conversions and not sensor and not key.startswith('ALLSKYTEAM_MAP__'):
            if key not in ('VIRTUALSKY__FLIP_H', 'VIRTUALSKY__FLIP_V', 'SYNCAPI__UPLOAD_VIDEO'):
                raise RuntimeError('No native mapping for ' + key)
            reason = 'No native save mapping'
        catalogue[key] = dict(area=area, tab=tab, group=tab, label=field.label.text,
                              type=kind, reason=reason, storage=conversions.get(key),
                              help=_literal(field.description or "") or help_text.get(key))
    if len(catalogue) != len(fields):
        raise RuntimeError('Incomplete configuration classification')
    return catalogue, form, secrets


def bound_form():
    form = schema()[1]()
    for field in form:
        if hasattr(field, 'choices') and not field.choices and field.name.endswith('_USER_VAR_SLOT'):
            field.choices = Native.SENSOR_SLOT_choices
    return form


def locked_groups(data, oauth):
    groups = {'YOUTUBE'} if oauth else set()
    for key in schema()[2]:
        if get(data, key, None) or get(data, key + '_E', None):
            groups.add(key.split('__')[0])
    for key in schema()[0]:
        if embedded(get(data, key, None)):
            groups.add(key.split('__')[0])
    return groups


def classify(name, data, locks):
    field = schema()[0][name]
    group, _, leaf = name.partition('__')
    value = get(data, name, None)
    if isinstance(value, (dict, list)) and not isinstance(get(defaults(), name, None), type(value)):
        return 'excluded'
    if embedded(value):
        return 'excluded'
    if field['reason']:
        return field['reason']
    if name == 'ALLSKYTEAM_MAP__LOCATION_ACCURACY' and data.get('PRIVACY_MODE'):
        return 'Locked by privacy mode'
    if group in locks and (DESTINATION.fullmatch(leaf) or
                           group == 'TEMP_SENSOR' and re.fullmatch('[A-Z]_PIN_1', leaf)
                           and str(data[group].get(leaf[0] + '_CLASSNAME', '')).startswith('mqtt_broker_')):
        return 'Saved credentials. Change the destination in Config.'
    if get(data, name) is MISSING and not ROI.fullmatch(name):
        return 'Unavailable in this revision'
    return None


def choices(field):
    if isinstance(field.choices, dict):
        groups = field.choices.values()
    else:
        groups = [field.choices]
    return [dict(value=str(value), label=str(label)) for group in groups for value, label, *_ in group]


def form_value(key, value):
    if (key == 'YOUTUBE__TAGS_STR' or key.endswith('COLOR')) and isinstance(value, list):
        return ','.join(map(str, value))
    if schema()[0][key]['type'] == 'choice' and type(value) is int:
        return str(value)
    return value


def validate_patch(data, values, patch, bounds):
    """Only touched fields and their dependent rules run. No WebUI save or device initialization."""
    from ..exposure.qhy5lii_c import limits
    from .setting_schema import EXPOSURE
    form = bound_form()
    metadata = schema()[0]
    for field in form:
        key = field.name
        field.data = form_value(key, values.get(key, get(data, key, None))) if key not in schema()[2] else None
        field.errors = []
    clean = {}
    for key, value in patch.items():
        field = form[key]
        spec = metadata[key]
        kind = spec['type']
        if embedded(value):
            raise Rejected("Unsupported setting")
        if key.startswith('CCD_CONFIG__') and key.endswith('__GAIN'):
            if type(value) not in (int, float) or not math.isfinite(value) or value != int(value):
                raise Rejected("Invalid gain")
        if kind == 'number':
            if type(value) not in (int, float) or abs(value) >= 1e12 or not math.isfinite(value):
                raise Rejected("Invalid number")
            value = float(value)
        elif kind == 'integer':
            if type(value) is not int or not -(2**63) <= value < 2**63:
                raise Rejected("Invalid integer")
        elif kind == 'boolean':
            if type(value) is not bool:
                raise Rejected("Invalid boolean")
        elif type(value) is not str or '\x00' in value:
            raise Rejected("Invalid text")
        if key in ('ALLSKYMAP__MAP_LATITUDE', 'ALLSKYMAP__MAP_LONGITUDE') and value.strip() and not math.isfinite(float(value)):
            raise Rejected("Invalid number")
        if kind == 'choice' and value not in {x['value'] for x in choices(field)}:
            raise Rejected("Invalid choice")
        if key in ('PYCURL_CAMERA__URL', 'IMAGE_OVERLAY__A_URL', 'ADSB__DUMP1090_URL',
                   'SYNCAPI__BASEURL', 'ALLSKYMAP__API_URL', 'S3UPLOAD__ENDPOINT_URL') and value:
            from urllib.parse import urlsplit
            parsed = urlsplit(value)
            if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username is not None:
                raise Rejected("Invalid destination")
        if type(value) is str and ('{' in value or '}' in value):
            # Keep template formatting away from attribute traversal and unbounded widths.
            if re.search(r'\{[^{}:]*[.\[]|\{[^{}]*:[^{}]*\d{5}|\{[^{}]+\{', value):
                raise Rejected("Invalid template")
        field.data = value
        clean[key] = value

    validate = set(patch)
    for related in (('ALLSKYTEAM_MAP__ENABLE','ALLSKYTEAM_MAP__IMAGE_URL','ALLSKYTEAM_MAP__WEBSITE_URL'),
                    ('ALLSKYMAP__ENABLE','ALLSKYMAP__API_URL'),
                    ('STARTRAILS_MOONMODE_THOLD','STARTRAILS_MOON_ALT_THOLD','STARTRAILS_MOON_PHASE_THOLD'),
                    ('IMAGE_ASI676MC_REPAIR__HIGHLIGHT_BLEND_START_RATIO',
                     'IMAGE_ASI676MC_REPAIR__HIGHLIGHT_BLEND_END_RATIO')):
        if patch.keys() & set(related):
            validate.update(related)
    for key in validate:
        if key not in patch and embedded(form[key].data):
            raise Rejected("Check dependent setting in Config")
        if not form[key].validate(form):
            raise Rejected("Setting failed application validation")
    for key, value in clean.items():
        if key == 'YOUTUBE__TAGS_STR':
            clean[key] = list(dict.fromkeys(t.strip() for t in value.split(',') if t.strip()))
        elif key.endswith('COLOR') and isinstance(get(defaults(), key), list):
            clean[key] = [int(x) for x in value.split(',')]
        elif metadata[key]['storage'] == 'int':
            clean[key] = int(value)
        elif key in EXPOSURE or key == 'CAMERA_SQM__EXPOSURE':
            clean[key] = round(value, 6)
        elif key in ('LOCATION_LATITUDE','LOCATION_LONGITUDE','CAMERA_SQM__GAIN') or key.endswith('__GAIN') and key.startswith('CCD_CONFIG__'):
            clean[key] = round(value, 3)

    candidate = apply(data, clean)
    # Feed defaults for unrelated combinations so broken legacy values cannot veto an edit.
    groups = ('CCD_EXPOSURE_', 'PYCURL_CAMERA__', 'TEXT_PROPERTIES__PIL_FONT_', 'ADU_ROI_',
              'SQM_ROI_', 'IMAGE_CROP_ROI_', 'IMAGE_BORDER__', 'FILETRANSFER__UPLOAD_', 'S3UPLOAD__')
    relevant = tuple(g for g in groups if any(k.startswith(g) for k in patch))
    if relevant or 'FILETRANSFER__HOST' in patch:
        for field in form:
            k = field.name
            if not k.startswith(relevant) and k not in ('FILETRANSFER__HOST', 'CAMERA_INTERFACE'):
                field.data = get(defaults(), k, 0)
            field.errors = []
        if 'FILETRANSFER__HOST' in patch:
            for k in values:
                if k.startswith('FILETRANSFER__UPLOAD_'):
                    form[k].data = values[k]
        Native.validate_combinations(form)
        if any(form[k].errors for k in patch):
            raise Rejected("Incompatible combination")
    if any(k.startswith(('CCD_CONFIG__','CCD_EXPOSURE_', 'TARGET_ADU', 'IMAGE_STACK_COUNT')) for k in patch):
        bounds.check(candidate)
        for mode in ('day', 'night', 'moon'):
            interval = limits(candidate, mode, bounds.min_exposure, bounds.max_exposure)
            minimum = 'CCD_EXPOSURE_MIN_DAY' if mode == 'day' else 'CCD_EXPOSURE_MIN'
            for k in ('CCD_EXPOSURE_MAX','CCD_EXPOSURE_DEF',minimum):
                if k in patch and (patch[k] or k == 'CCD_EXPOSURE_MAX'):
                    if not interval['lo'] <= patch[k] <= interval['hi'] or not clean[k]:
                        raise Rejected("Exposure outside effective bounds")
            if 'CCD_EXPOSURE_MAX' in patch and candidate[minimum] > candidate['CCD_EXPOSURE_MAX']:
                raise Rejected("Invalid exposure minimum")
    if clean.get('PRIVACY_MODE', candidate.get('PRIVACY_MODE')) and 'ALLSKYTEAM_MAP__LOCATION_ACCURACY' in patch:
        raise Rejected("Privacy mode")
    if clean.get('IMAGE_ASI676MC_REPAIR__GALLERY_ENABLE') and not candidate['IMAGE_ASI676MC_REPAIR']['ENABLE']:
        raise Rejected("Repair is disabled")
    if clean.get('ALLSKYMAP__ENABLE') and not (data['ALLSKYMAP'].get('API_KEY') or data['ALLSKYMAP'].get('API_KEY_E')):
        raise Rejected("Configure registration in Config")
    for key in patch:
        if ROI.fullmatch(key):
            x1, y1, x2, y2 = candidate[path(key)[0]] or [0] * 4
            if (x2 or y2 or x1 or y1) and not (x2 > x1 and y2 > y1):
                raise Rejected("Invalid region")
        if key.startswith(('FAN__THOLD_DIFF_', 'DEW_HEATER__THOLD_DIFF_')):
            group = key.split('__')[0]
            low, med, high = [candidate[group]['THOLD_DIFF_' + k] for k in ('LOW','MED','HIGH')]
            if not (low < med < high if group == 'FAN' else low > med > high):
                raise Rejected("Invalid thresholds")
    heater = candidate.get('DEW_HEATER', {})
    if patch.keys() & {'DEW_HEATER__THOLD_ENABLE','DEW_HEATER__TEMP_USER_VAR_SLOT','DEW_HEATER__DEWPOINT_USER_VAR_SLOT'}:
        if heater['THOLD_ENABLE'] and heater['TEMP_USER_VAR_SLOT'] == heater['DEWPOINT_USER_VAR_SLOT']:
            raise Rejected("Duplicate sensors")
    if any(re.fullmatch(r'TEMP_SENSOR__[A-Z]_(USER_VAR_SLOT|PIN_1)', k) for k in patch):
        from .. import constants
        from ..sensor_slots import SENSOR_LETTERS, sensor_reading_count
        from ..devices import sensors
        occupied = set()
        for letter in SENSOR_LETTERS:
            sensor = candidate['TEMP_SENSOR']
            prefix = letter + '_'
            driver = sensor.get(prefix + 'CLASSNAME')
            if not driver:
                continue
            if driver.startswith('mqtt_broker_'):
                topics = sensor[prefix + 'PIN_1'].split(',')
                if not all(topics) or len(set(topics)) != len(topics):
                    raise Rejected("Invalid sensor topics")
            start = constants.SENSOR_INDEX_MAP[sensor[prefix + 'USER_VAR_SLOT']]
            slots = set(range(start, start + sensor_reading_count(getattr(sensors, driver))))
            if occupied & slots or not slots <= set(range(60)):
                raise Rejected("Invalid sensor slots")
            occupied.update(slots)
    return clean
