"""Advisory effects, never authority. Only reviewed names cross the tool boundary."""
import sqlite3

from .setting_schema import Rejected

MESSAGES = {
    "CANNOT_COMPARE": "Cannot compare saved and loaded settings. Check pending changes before reloading.",
    "NOT_LOADED": "Saving alone never reloads the camera. Check the loaded marker before a separate reload.",
    "OTHERS_PENDING": "A reload would also apply other saved changes.",
    "JSQM_SCALE": "Maximum exposure and night gain set the relative jSQM scale. Historical comparisons may change.",
    "IMAGE_GEOMETRY": "Scale or flips can mix image geometry in derived media, affect lens calibration and exclude mismatched frames.",
}


def effects(conn, current, values, diff, projection, compare):
    marker = conn.execute("SELECT value FROM state WHERE key='CONFIG_ID'").fetchone()
    loaded = int(marker[0]) if marker and str(marker[0]).isdecimal() and len(str(marker[0])) < 19 else None
    pending, other, reload_required = [], None, None
    if loaded == current:
        other, reload_required = False, True
    elif loaded and 0 < loaded < current:
        try:
            before = projection(conn, loaded)
            if "YOUTUBE__TAGS_STR" in values:
                tags = "YOUTUBE__TAGS_STR"
                if set(before[tags] or []) == set(values[tags] or []):
                    before[tags] = values[tags]
            pending = sorted(k for k in values if k not in diff and values[k] != before[k])
            reload_required = any(before[k] != v["after"] for k, v in diff.items())
            if compare:
                other = compare(current, loaded)
        except (Rejected, sqlite3.Error, ValueError):
            # Missing historical data must not block a valid save.
            pass
    codes = ["NOT_LOADED"] if reload_required is not False else []
    if other is None:
        codes.append("CANNOT_COMPARE")
    if pending or other:
        codes.append("OTHERS_PENDING")
    if diff.keys() & {"CCD_EXPOSURE_MAX", "CCD_CONFIG__NIGHT__GAIN"}:
        codes.append("JSQM_SCALE")
    if diff.keys() & {"IMAGE_SCALE", "IMAGE_FLIP_H", "IMAGE_FLIP_V", "IMAGE_ROTATE", "IMAGE_ROTATE_ANGLE"} or any(k.startswith(("IMAGE_CROP_ROI_", "IMAGE_BORDER__")) for k in diff):
        codes.append("IMAGE_GEOMETRY")
    return dict(loaded_revision_marker=loaded, reload_required=reload_required,
                comparison="cannot compare" if other is None else "compared",
                pending_settings=pending[:32], other_pending=other,
                warnings=[dict(code=c, message=MESSAGES[c]) for c in codes])
