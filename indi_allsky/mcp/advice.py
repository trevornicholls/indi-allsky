"""Advisory effects, never authority. Only reviewed names cross the tool boundary."""
import sqlite3

from .setting_schema import CAPTURE_FIELDS, Rejected

MESSAGES = {
    "NOT_LOADED": "Saving alone never reloads the camera. Check the loaded marker before a separate reload.",
    "OTHERS_PENDING": "A reload would also apply other saved changes.",
    "JSQM_SCALE": "Maximum exposure and night gain set the relative jSQM scale. Historical comparisons may change.",
    "IMAGE_GEOMETRY": "Scale or flips can mix image geometry in derived media, affect lens calibration and exclude mismatched frames.",
}
# Keep opaque data inside SQLite. Compare both directions by path, ignoring
# object key order and set-valued YouTube tags. Ordered arrays retain indices.
_OMIT = ", ".join("'$." + name.replace("__", ".") + "'" for name in (*CAPTURE_FIELDS, "MCP"))
_LEAVES = f"""
    SELECT CASE WHEN j.path='$.YOUTUBE.TAGS' THEN j.path ELSE j.fullkey END,
           CASE WHEN j.type='real' THEN 'integer' ELSE j.type END, j.atom
    FROM config AS c, json_tree(json_remove(c.data, {_OMIT})) AS j WHERE c.id=?
"""
_OTHER = f"SELECT EXISTS({_LEAVES} EXCEPT {_LEAVES}) OR EXISTS({_LEAVES} EXCEPT {_LEAVES})"


def effects(conn, current, values, diff, projection):
    marker = conn.execute("SELECT value FROM state WHERE key='CONFIG_ID'").fetchone()
    loaded = int(marker[0]) if marker and str(marker[0]).isdecimal() and len(str(marker[0])) < 19 else None
    pending, other, reload_required = [], None, None
    if loaded == current:
        other, reload_required = False, True
    elif loaded and 0 < loaded < current:
        try:
            before = projection(conn, loaded)
            pending = sorted(k for k in values if k not in diff and values[k] != before[k])
            reload_required = any(before[k] != v["after"] for k, v in diff.items())
            other = bool(conn.execute(_OTHER, (current, loaded, loaded, current)).fetchone()[0])
        except (Rejected, sqlite3.Error, ValueError):
            # Missing historical data must not block a valid save.
            pass
    codes = ["NOT_LOADED"] if reload_required is not False else []
    if pending or other:
        codes.append("OTHERS_PENDING")
    if diff.keys() & {"CCD_EXPOSURE_MAX", "CCD_CONFIG__NIGHT__GAIN"}:
        codes.append("JSQM_SCALE")
    if diff.keys() & {"IMAGE_SCALE", "IMAGE_FLIP_H", "IMAGE_FLIP_V"}:
        codes.append("IMAGE_GEOMETRY")
    return dict(loaded_revision_marker=loaded, reload_required=reload_required,
                comparison="cannot compare" if other is None else "compared",
                pending_settings=pending, other_pending=other,
                warnings=[dict(code=c, message=MESSAGES[c]) for c in codes])
