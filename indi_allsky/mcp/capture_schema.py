"""Inventory of the three capture tabs. Membership never confers permission."""

from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from math import isfinite
from pathlib import Path

from jinja2 import Environment, nodes
from wtforms.fields.core import UnboundField

from ..exposure import qhy5lii_c
from ..flask.forms import IndiAllskyConfigForm


MODES = ("DAY", "NIGHT", "MOONMODE")
MODE_FIELDS = {f"CCD_CONFIG__{mode}__{key}": (mode, key)
               for mode in MODES for key in ("GAIN", "BINNING")}


@lru_cache(maxsize=1)
def tabs():
    root = Path(__file__).resolve().parents[1] / "flask/templates"
    env = Environment()
    seen = set()
    result = {}

    def visit(tab, filename):
        if filename in seen:
            return
        seen.add(filename)
        tree = env.parse((root / filename).read_text(encoding="utf-8"))
        for item in tree.find_all(nodes.Getattr):
            if isinstance(item.node, nodes.Name) and item.node.name == "form_config":
                if isinstance(getattr(IndiAllskyConfigForm, item.attr, None), UnboundField):
                    result[item.attr] = tab
        for include in tree.find_all(nodes.Include):
            if isinstance(include.template, nodes.Const):
                visit(tab, include.template.value)

    for tab in ("camera", "image", "processing"):
        visit(tab, f"config/{tab}.html")
    return result


def inventory(enabled):
    """Internal field inventory for subsequent review. Only counts cross MCP."""
    def classify(key):
        if key in enabled:
            return "reviewed"
        if key.startswith(("INDI_", "PYCURL_", "FITSHEADERS__", "LIBCAMERA__MQTT",
                           "LIBCAMERA__EXTRA_OPTIONS", "CAPTURE_HOOK", "IMAGE_SAVE_HOOK",
                           "IMAGE_EXPORT", "DETECT_MASK", "CCD_TEMP_SCRIPT", "CAMERA_INTERFACE",
                           "CAPTURE_PAUSE", "FOCUS_MODE", "IMAGE_CIRCLE_MASK__", "CCD_CONFIG__EXPOSURE_CLASSNAME")):
            return "restricted"
        if key.startswith(("KEOGRAM", "REALTIME_KEOGRAM", "LONGTERM_KEOGRAM", "STARTRAILS",
                           "FISH2PANO", "IMAGE_SAVE_", "IMAGE_FILE_", "CIRCULAR_DISPLAY")):
            return "cross_group"
        if key.startswith(("LIBCAMERA__", "TEST_CAMERA__", "IMAGE_ASI676MC", "ACCUM_CAMERA",
                           "CCD_", "CAMERA_SQM", "IMAGE_CALIBRATE", "IMAGE_STACK", "CFA_")):
            return "device_review"
        return "pending_review"
    return {key: (tab, classify(key)) for key, tab in tabs().items()}


def counts(enabled):
    return {tab: dict(Counter(status for group, status in inventory(enabled).values() if group == tab))
            for tab in ("camera", "image", "processing")}


@dataclass(frozen=True)
class CameraBounds:
    min_gain: float
    max_gain: float
    min_bin: int
    max_bin: int
    min_exposure: float
    max_exposure: float

    @classmethod
    def from_camera(cls, camera):
        return cls(camera.minGain, camera.maxGain, camera.minBinning, camera.maxBinning,
                   camera.minExposure, camera.maxExposure)

    def __post_init__(self):
        numbers = (self.min_gain, self.max_gain, self.min_exposure, self.max_exposure)
        if (not all(type(x) in (float, int) and isfinite(x) for x in numbers)
                or type(self.min_bin) is not int or type(self.max_bin) is not int
                or not 0 <= self.min_gain <= self.max_gain
                or not 0 < self.min_bin <= self.max_bin
                or not 0 < self.min_exposure <= self.max_exposure):
            raise ValueError("Missing or invalid camera bounds")

    def check(self, config):
        if not qhy5lii_c.enabled(config):
            raise ValueError("Expected QHY controller")
        for mode in ("day", "night", "moon"):
            group = config["CCD_CONFIG"]["MOONMODE" if mode == "moon" else mode.upper()]
            limits = qhy5lii_c.limits(config, mode, self.min_exposure, self.max_exposure)
            if (not self.min_gain <= group["GAIN"] <= self.max_gain
                    or limits["cap"] != group["GAIN"]
                    or not self.min_bin <= group["BINNING"] <= self.max_bin):
                raise ValueError("Outside supported mode bounds")
