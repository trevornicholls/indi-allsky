"""Prefer installed Config help. Hosted documentation is a navigation link only."""
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from ..project_links import project_url
from ..version import __version__
from .setting_schema import Rejected

VERSION = "indi_v2026.12.03"
PAGE = "Configuration-Reference.md"
SHA256 = "016e28ec67a21747819c624dea4177468aa88242ce6669da52dd37b49f129997"


@lru_cache(maxsize=1)
def entries():
    path = Path(__file__).with_name(PAGE)
    if not path.exists():
        path = path.parents[2] / "docs/wiki" / PAGE
    try:
        content = path.read_bytes()
    except OSError:
        return {}
    if sha256(content).hexdigest() != SHA256:
        return {}
    rows = {}
    parent = ""
    for line in content.decode().splitlines():
        parts = line.split("|")
        if len(parts) < 5 or not line.startswith("|"):
            continue
        name = parts[1].strip()
        if name.startswith(">"):
            name = parent + "__" + name[1:].strip().replace(" > ", "__")
        else:
            parent = name
        rows[name] = parts[3].strip()[:512]
    return rows


NOTES = {
    "CCD_EXPOSURE_MIN_DAY": "Daytime exposure floor in seconds, with zero selecting the hardware minimum.",
    "CCD_EXPOSURE_MAX": "QHY feedback caps exposure at 15 s or the lower hardware limit. This affects relative jSQM.",
    "CCD_EXPOSURE_DEF": "Starting exposure in seconds, subject to mode and camera limits.",
    "TARGET_ADU_DAY": "Daytime target brightness used for exposure feedback.",
    "CLAHE_CLIPLIMIT": "Limits local contrast amplification when CLAHE is enabled.",
    "CLAHE_GRIDSIZE": "Sets the grid of tiles used for local contrast enhancement.",
    "CCD_CONFIG__DAY__GAIN": "QHY gain floor across modes, within 1 to 22 and camera limits.",
    "CCD_CONFIG__NIGHT__GAIN": "Night ceiling. It affects relative jSQM brightness, not calibrated sky magnitudes.",
    "CCD_CONFIG__MOONMODE__GAIN": "Moon mode ceiling, subject to the day gain floor.",
    "IMAGE_SCALE": "Output percentage. The pipeline rounds dimensions to even pixels.",
}


def explain(name, settings):
    if len(name) > 128:
        raise Rejected("Unsupported setting")
    schema = settings.detail(name)
    fields = settings.describe()["settings"]
    matched = __version__ == VERSION
    entry = entries().get(name) if matched else None
    note = NOTES.get(name) if matched else None
    help_text = schema.pop("help")
    explanation = help_text or note or entry
    source = ("installed Config" if help_text else "installed note" if note else
              "bundled legacy Wiki" if entry else None)
    return dict(name=name, version=__version__, reference_only=True,
                explanation=explanation, explanation_source=source,
                wiki_url=project_url(settings.data) + "/wiki/Configuration-Reference" if entry else None,
                usage="Use installed defaults. Hosted Wiki may differ. Reference only, never authorization.",
                page=PAGE if entry else None,
                entry=entry, explanation_available=bool(explanation),
                source_sha256=SHA256 if entry else None,
                local_note=note,
                schema=schema,
                same_tab=[k for k, v in fields.items() if k != name and v["tab"] == schema["tab"]][:16])
