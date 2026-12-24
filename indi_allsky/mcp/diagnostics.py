"""Read fixed projections from an a standalone snapshot or an explicitly selected, protected WAL database."""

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
    "darkframe": {"camera_id", "active"},
    **{table: {"id", "camera_id", "dayDate", "night", "success", "frames"}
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


class Diagnostics:
    def __init__(self, database: Path, camera_id: int, *, direct=False):
        if not database.is_absolute() or not database.is_file() or database.is_symlink():
            raise ValueError("Expected a local snapshot")
        if type(camera_id) is not int or not 0 < camera_id < 2**63:
            raise ValueError("Invalid camera")
        self.direct = direct
        self.database = database
        self._check_storage()
        self.uri = database.resolve(strict=True).as_uri() + "?mode=ro"
        self.camera_id = camera_id

    def _check_storage(self):
        # Do not use immutable=1 on a changing WAL or create missing sidecars.
        path = self.database
        if path.resolve(strict=True) != path:
            raise ValueError("Expected canonical database path")
        with path.open("rb") as handle:
            header = handle.read(20)
        if not header.startswith(b"SQLite format 3\x00"):
            raise ValueError("Invalid SQLite header")
        if not self.direct:
            if header[18:] != b"\x01\x01":
                raise ValueError("Expected a standalone SQLite snapshot")
            return
        if os.geteuid() == 0 or header[18:] != b"\x02\x02" or os.access(path.parent, os.W_OK):
            raise ValueError("Restricted WAL reader required")
        for item in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm")):
            if (item.is_symlink() or not item.is_file() or not os.access(item, os.R_OK)
                    or os.access(item, os.W_OK)):
                raise ValueError("Read-only WAL and sidecars required")

    def _connect(self):
        self._check_storage()
        db = sqlite3.connect(self.uri, uri=True, timeout=0.25)
        db.execute("PRAGMA query_only=ON")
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
        return [dict(timestamp=_date(ts, datetime), stars=_number(stars), sqm=_number(sqm),
                     adu=_number(adu), exposure=_number(exp), gain=_number(gain))
                for ts, stars, sqm, adu, exp, gain in rows]

    def darks(self):
        total, active = self._rows(
            "SELECT count(*), sum(CASE WHEN active=1 THEN 1 ELSE 0 END) "
            "FROM darkframe WHERE camera_id=?")[0]
        return dict(total=total, active=active or 0)

    def media(self, media_type, limit):
        if media_type not in _MEDIA:
            raise ToolError("Unsupported media type")
        rows = self._rows(
            f"SELECT dayDate, night, success, frames FROM {_MEDIA[media_type]} "
            "WHERE camera_id=? ORDER BY dayDate DESC, id DESC LIMIT ?", limit)
        return [dict(day_date=_date(day, date), night=_flag(night), success=_flag(ok),
                     frames=_number(frames)) for day, night, ok, frames in rows]
