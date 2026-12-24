"""Reviewed, flat subset of the real Config UI. Never enumerate hidden keys to clients."""

import math
from collections import Counter

from wtforms import BooleanField, FloatField, Form, IntegerField, SelectField
from wtforms.fields.core import UnboundField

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


class Rejected(Exception):
    """Only fixed, public messages may cross the SDK boundary."""


def require_fields(names):
    if not names or any(name not in FIELDS for name in names):
        raise Rejected("Unsupported setting")


def _classify(name, field):
    # Triage aids only. No classification grants permission.
    if name in FIELDS:
        return "reviewed"
    if name.startswith(("CCD_", "IMAGE_STRETCH__", "WHITE_BALANCE_", "DETECT_")) and (
        field.field_class in (BooleanField, FloatField, IntegerField)
        and not any(word in name for word in ("MASK", "PATH", "URL", "PORT", "DEVICE", "KEY"))
    ):
        return "pending_review"
    return "restricted_or_unclassified"


def discover():
    counts = Counter(_classify(name, field) for name, field in vars(IndiAllskyConfigForm).items()
                     if isinstance(field, UnboundField))
    settings = {}
    for field in SafeForm():
        name = field.name
        spec = {"label": field.label.text, "type": _TYPES[type(field)], "group": FIELDS[name]}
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
        "settings": settings, "coverage": dict(counts),
        "constraints": [
            "Default and minimum exposures must not exceed maximum exposure.",
            "CLAHE uses the corresponding day or night contrast switch.",
            "Star detection uses the threshold for the selected method when enabled.",
        ],
    }


def validate(values, changed=()):
    """Strict JSON types before WTForms coercion. Validate the resulting combination."""
    require_fields(values)
    clean = {}
    for field in SafeForm():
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
    if not SafeForm(data=clean).validate():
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


def project(data):
    return validate({key: data.get(key) for key in FIELDS})
