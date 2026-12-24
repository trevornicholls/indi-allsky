"""Read fixed projections from a standalone snapshot or an explicitly selected, protected WAL database."""

from contextlib import closing
from datetime import date, datetime
import math
import os
from pathlib import Path
import sqlite3

from mcp.server.mcpserver.exceptions import ToolError

_MEDIA = {
    "timelapse": "video",
    "mini_timelapse": "minivideo",
    "keogram": "keogram",
    "startrails": "startrail",
    "startrails_video": "startrailvideo",
}
_COLUMNS = {
    "image": {"id", "camera_id", "createDate", "stars", "sqm", "adu", "exposure", "gain"},
    "darkframe": {"camera_id", "active", "exposure", "gain", "binmode", "bitdepth"},
    **{table: {"id", "camera_id", "dayDate", "night", "success", "frames", "createDate"}
       for table in _MEDIA.values()},
}


def _authorize(action, table, column, database, source):
    if action == sqlite3.SQLITE_SELECT and not source:
        return sqlite3.SQLITE_OK
    if (action == sqlite3.SQLITE_READ and database == "main" and not source
            and column in _COLUMNS.get(table, ())):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION and column in ("count", "sum") and not source:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _number(value):
    # SQLite column affinity alone does not prevent text or blobs in numeric fields.
    if isinstance(value, (int, float)) and math.isfinite(value):
        return value
    return None


def _flag(value):
    return bool(value) if value in (0, 1) else None


def _date(value, kind):
    try:
        return kind.fromisoformat(value).isoformat()
    except (ValueError, TypeError):
        return None


class Reconnect(ToolError):
    def __init__(self):
        super().__init__("RECONNECT_REQUIRED")


class CameraChanged(ToolError):
    def __init__(self):
        super().__init__("CAMERA_CHANGED")


class Diagnostics:
    def __init__(self, database: Path, camera_id: int, *, direct=False):
        if not database.is_absolute() or not database.is_file() or database.is_symlink():
            raise ValueError("Expected a local snapshot")
        if type(camera_id) is not int or not 0 < camera_id < 2**63:
            raise ValueError("Invalid camera")
        self.direct = direct
        self.database = database
        self._files = self._check_storage()
        self.uri = database.as_uri() + "?mode=ro"
        if not direct:
            # Only sealed, standalone fixtures. Never create sidecars to inspect one.
            self.uri += "&immutable=1"
            if database.stat().st_size > 16 * 1024 * 1024:
                raise ValueError("Expected small standalone fixture")
            with closing(sqlite3.connect(self.uri, uri=True)) as snapshot:
                if snapshot.serialize()[18:20] != b"\x01\x01":
                    raise ValueError("Expected standalone fixture")
        self.camera_id = camera_id

    def _check_storage(self):
        # Do not use immutable=1 on a changing WAL or create missing sidecars.
        path = self.database
        if path.resolve(strict=True) != path:
            raise ValueError("Expected canonical database path")
        if not self.direct:
            return None
        if os.geteuid() == 0 or os.access(path.parent, os.W_OK):
            raise ValueError("Restricted WAL reader required")
        identities = []
        for item in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm")):
            if (item.is_symlink() or not item.is_file() or not os.access(item, os.R_OK)
                    or os.access(item, os.W_OK)):
                raise ValueError("Read-only WAL and sidecars required")
            st = item.stat()
            identities.append((st.st_dev, st.st_ino))
        return identities

    def _connect(self):
        # Landlock grants are inode-specific. Refuse turnover until a fresh
        # forced stdio launch resolves all three files again.
        try:
            if self._files != self._check_storage():
                raise Reconnect()
            db = sqlite3.connect(self.uri, uri=True, timeout=0.25)
        except (OSError, ValueError, sqlite3.Error):
            if self.direct:
                raise Reconnect() from None
            raise
        # Only SQLite may open and close the database, including mode checks.
        try:
            db.execute("PRAGMA query_only=ON")
            if self.direct:
                if db.execute("PRAGMA journal_mode").fetchone() != ("wal",):
                    raise Reconnect()
                db.execute("BEGIN")
                # Use the same read snapshot as the requested projection.
                row = db.execute("SELECT c.id FROM camera c JOIN state s ON s.value=CAST(c.id AS TEXT) "
                                 "WHERE s.key='DB_CAMERA_ID' AND c.id=? AND c.local=1 AND c.hidden=0",
                                 (self.camera_id,)).fetchone()
                if not row:
                    raise CameraChanged()
                if self._files != self._check_storage():
                    raise Reconnect()
        except (sqlite3.OperationalError, OSError, ValueError):
            db.close()
            raise Reconnect() from None
        except BaseException:
            db.close()
            raise
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1_048_576)
        db.set_authorizer(_authorize)
        # Cap VM work even on unindexed or empty queries.
        remaining = iter(range(5000))
        db.set_progress_handler(lambda: next(remaining, None) is None, 1000)
        return db

    def _rows(self, sql, limit=None):
        args = (self.camera_id,)
        if limit is not None:
            if type(limit) is not int or not 1 <= limit <= 100:
                raise ToolError("Limit must be 1 to 100")
            args += (limit,)
        try:
            with closing(self._connect()) as db:
                return db.execute(sql, args).fetchall()
        except (sqlite3.Error, OSError, ValueError):
            raise ToolError("Diagnostic data unavailable") from None

    def history(self, limit):
        rows = self._rows(
            "SELECT createDate, stars, sqm, adu, exposure, gain FROM image "
            "WHERE camera_id=? ORDER BY createDate DESC, id DESC LIMIT ?", limit)
        return [dict(timestamp=_date(ts, datetime), stars=_number(stars), jsqm_relative=_number(sqm),
                     adu=_number(adu), exposure=_number(exp), gain=_number(gain))
                for ts, stars, sqm, adu, exp, gain in rows]

    def darks(self):
        with closing(self._connect()) as db:
            total, active = db.execute(
                "SELECT count(*), sum(CASE WHEN active=1 THEN 1 ELSE 0 END) "
                "FROM darkframe WHERE camera_id=?", (self.camera_id,)).fetchone()
            rows = db.execute(
                "SELECT exposure, gain, binmode, bitdepth, count(*), sum(CASE WHEN active=1 THEN 1 ELSE 0 END) "
                "FROM darkframe WHERE camera_id=? GROUP BY exposure,gain,binmode,bitdepth "
                "ORDER BY exposure,gain,binmode,bitdepth LIMIT 51", (self.camera_id,)).fetchall()
        return dict(total=total, active=active or 0, truncated=len(rows) > 50,
                    groups=[dict(exposure_seconds=_number(e), gain=_number(g), binning=_number(b),
                                 bits=_number(bits), total=n, active=a)
                            for e, g, b, bits, n, a in rows[:50]])

    def media(self, media_type, limit):
        if media_type not in _MEDIA:
            raise ToolError("Unsupported media type")
        rows = self._rows(
            f"SELECT dayDate, night, success, frames, createDate FROM {_MEDIA[media_type]} "
            "WHERE camera_id=? ORDER BY dayDate DESC, id DESC LIMIT ?", limit)
        return [dict(media_type=media_type, day_date=_date(day, date), night=_flag(night),
                     success=_flag(ok), frames=_number(frames), generation_record_local=_date(ts, datetime),
                     publication="unknown") for day, night, ok, frames, ts in rows]
