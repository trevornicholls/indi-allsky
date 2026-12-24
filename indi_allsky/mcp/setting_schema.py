"""Reviewed, flat subset of the real Config UI. Never enumerate hidden keys to clients."""

import math
from copy import deepcopy
from collections import Counter

from wtforms import BooleanField, FloatField, Form, IntegerField, SelectField
from .capture_schema import MODE_FIELDS, counts, inventory, tabs

from ..flask.forms import IndiAllskyConfigForm

EXPOSURE = ("CCD_EXPOSURE_MAX", "CCD_EXPOSURE_DEF", "CCD_EXPOSURE_MIN", "CCD_EXPOSURE_MIN_DAY")
GROUPS = {
    "camera": EXPOSURE + ("TARGET_ADU", "TARGET_ADU_DAY", "TARGET_ADU_DEV", "TARGET_ADU_DEV_DAY"),
    "contrast": ("DAYTIME_CONTRAST_ENHANCE", "NIGHT_CONTRAST_ENHANCE",
                 "CLAHE_CLIPLIMIT", "CLAHE_GRIDSIZE"),
    "stars": ("DETECT_STARS", "DETECT_STARS_METHOD", "DETECT_STARS_THOLD",
              "DETECT_STARS_SEP_THOLD", "DETECT_STARS_SEP_MAX_RADIUS"),
    "image": ("IMAGE_SCALE", "IMAGE_FLIP_H", "IMAGE_FLIP_V"),
}
FIELDS = {name: group for group, names in GROUPS.items() for name in names}
_TYPES = {BooleanField: "boolean", FloatField: "number", IntegerField: "integer", SelectField: "choice"}

# Bind only reviewed WTForms fields. The full Flask form includes other validators
# which may consult hardware, filesystem paths or remote services.
SafeForm = type("SafeForm", (Form,), {
    name: getattr(IndiAllskyConfigForm, name) for name in FIELDS
})


CAPTURE_FIELDS = {**FIELDS, **dict.fromkeys(MODE_FIELDS, "camera")}
CaptureForm = type("CaptureForm", (SafeForm,), {
    name: getattr(IndiAllskyConfigForm, name) for name in MODE_FIELDS
})


class Rejected(Exception):
    """Only fixed, public messages may cross the SDK boundary."""


def require_fields(names, bounds=None):
    allowed = CAPTURE_FIELDS if bounds else FIELDS
    if not names or any(name not in allowed or name not in tabs() for name in names):
        raise Rejected("Unsupported setting")


def discover(bounds=None):
    allowed = CAPTURE_FIELDS if bounds else FIELDS
    require_fields(allowed, bounds)
    coverage = Counter(status for _, status in inventory(allowed).values())
    settings = {}
    for field in (CaptureForm if bounds else SafeForm)():
        name = field.name
        spec = {"label": field.label.text, "type": _TYPES[type(field)],
                "group": allowed[name], "tab": tabs()[name]}
        if name in MODE_FIELDS:
            mode, key = MODE_FIELDS[name]
            if key == "GAIN":
                spec.update(camera_range=[bounds.min_gain, bounds.max_gain],
                            type="integer", writable=True,
                            role="floor" if mode == "DAY" else "ceiling",
                            floor_field="CCD_CONFIG__DAY__GAIN")
            else:
                spec.update(camera_range=[bounds.min_bin, bounds.max_bin],
                            controller_values=[1], writable=False)
        if name in EXPOSURE:
            spec.update(unit="seconds", precision=6)
        if name in EXPOSURE[1:]:
            spec["maximum_field"] = "CCD_EXPOSURE_MAX"
        if name.startswith("CLAHE_"):
            spec["used_when_any"] = ["DAYTIME_CONTRAST_ENHANCE", "NIGHT_CONTRAST_ENHANCE"]
        if name.startswith("DETECT_STARS_"):
            spec["used_when"] = {"DETECT_STARS": True}
            if name != "DETECT_STARS_METHOD":
                method = "sep" if "_SEP_" in name else "template"
                spec["used_when"]["DETECT_STARS_METHOD"] = method
        if isinstance(field, SelectField):
            spec["choices"] = [dict(value=value, label=label) for value, label in field.choices]
        settings[name] = spec
    return {
        "settings": settings, "coverage": dict(coverage), "tabs": counts(allowed),
        "constraints": [
            "Default and minimum exposures must not exceed maximum exposure.",
            "CLAHE uses the corresponding day or night contrast switch.",
            "Star detection uses the threshold for the selected method when enabled.",
        ],
    }


def validate(values, changed=(), bounds=None):
    """Strict JSON types before WTForms coercion. Validate the resulting combination."""
    require_fields(values, bounds)
    form = CaptureForm if bounds else SafeForm
    clean = {}
    for field in form():
        name = field.name
        value = values.get(name)
        kind = _TYPES[type(field)]
        if kind == "number" and type(value) in (int, float) and abs(value) < 1e12:
            value = float(value)
            if not math.isfinite(value):
                raise Rejected("Invalid number")
        elif kind == "integer" and type(value) is int:
            pass
        elif kind == "boolean" and type(value) is bool:
            pass
        elif kind == "choice" and type(value) is str and value in dict(field.choices):
            pass
        else:
            raise Rejected("Invalid or unavailable setting value")
        clean[name] = value
    if not form(data=clean).validate():
        raise Rejected("Setting failed application validation")
    # Match AjaxConfigView's six-decimal storage after raw input validation.
    for name in EXPOSURE:
        if name in changed:
            clean[name] = round(clean[name], 6)
    if clean["CCD_EXPOSURE_MAX"] <= 0:
        raise Rejected("Maximum exposure rounds to zero")
    if any(clean[name] > clean["CCD_EXPOSURE_MAX"] for name in EXPOSURE[1:]):
        raise Rejected("Default or minimum exposure exceeds maximum")
    return clean


def apply_patch(data, patch):
    result = deepcopy(data)
    for name, value in patch.items():
        if name in MODE_FIELDS:
            mode, key = MODE_FIELDS[name]
            result["CCD_CONFIG"][mode][key] = value
        else:
            result[name] = value
    return result


def project(data, bounds=None):
    values = {key: data.get(key) for key in FIELDS}
    if bounds:
        try:
            for name, (mode, key) in MODE_FIELDS.items():
                values[name] = data["CCD_CONFIG"][mode][key]
            bounds.check(data)
        except (KeyError, TypeError, ValueError, OverflowError):
            raise Rejected("Incompatible camera settings") from None
    return validate(values, bounds=bounds)
