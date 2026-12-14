"""Private evidence lives and expires with the local startrail row."""
import hashlib
import logging
import re
from datetime import datetime, timedelta

from sqlalchemy.exc import SQLAlchemyError


KEY = 'private_trail_v1'


def public_trail_data(data):
    result = dict(data or {})
    result.pop(KEY, None)
    return result


def _identity(row, digest):
    return dict(camera_id=row.camera_id, day=row.dayDate.isoformat(),
                still_id=row.id, filename=row.filename, sha256=digest)


def _valid_frames(frames, count, *, allow_missing):
    if not isinstance(frames, list) or not frames or len(frames) != count:
        return False
    seen = set()
    for frame in frames:
        if not isinstance(frame, dict):
            return False
        image_id = frame.get('image_id')
        if type(image_id) is not int or image_id <= 0 or image_id in seen:
            return False
        seen.add(image_id)
        try:
            if datetime.fromisoformat(frame.get('mtime_utc')).utcoffset() != timedelta(0):
                return False
        except (ValueError, TypeError):
            return False
        stars = frame.get('stars')
        if stars is None and allow_missing and 'stars' in frame:
            continue
        if type(stars) is not int or stars < 0:
            return False
    return True


def matched_frames(row, frozen_sha256):
    """Local reader contract only. A match never grants publication approval."""
    record = row.data.get(KEY) if isinstance(row.data, dict) else None
    if not (row.success and row.night and isinstance(record, dict)):
        return None
    if type(record.get('task_id')) is not int or record['task_id'] <= 0:
        return None
    if not isinstance(frozen_sha256, str) or not re.fullmatch('[0-9a-f]{64}', frozen_sha256):
        return None
    if any(record.get(k) != v for k, v in _identity(row, frozen_sha256).items()):
        return None
    frames = record.get('frames')
    if _valid_frames(frames, row.frames, allow_missing=False):
        return frames
    return None


def save_trail_evidence(session, row, path, task_id, frames, *, natural_dawn_ns=None):
    """New row per generation. Keep the ordinary success update outside the savepoint."""
    if path.suffix.lower() not in ('.jpg', '.jpeg') or not row.frames:
        return
    try:
        if not _valid_frames(frames, row.frames, allow_missing=True):
            raise ValueError('incomplete contributor list')
        with path.open('rb') as jpeg:
            digest = hashlib.sha256()
            for chunk in iter(lambda: jpeg.read(262144), b''):
                digest.update(chunk)
            if jpeg.tell() != row.fileSize:
                raise ValueError('changed JPEG size')
        evidence = dict(_identity(row, digest.hexdigest()), task_id=task_id, frames=frames,
                        natural_dawn_ns=natural_dawn_ns)
    except (OSError, TypeError, ValueError) as exc:
        logging.getLogger('indi_allsky').warning(
            'Star trail evidence unavailable for task %s (%s)', task_id, type(exc).__name__)
        return

    # Keep the ordinary update outside the savepoint and avoid locking during hashing.
    session.flush()
    try:
        with session.begin_nested():
            row.data = {**(row.data or {}), KEY: evidence}
    except (TypeError, SQLAlchemyError) as exc:
        logging.getLogger('indi_allsky').warning(
            'Star trail evidence unavailable for task %s (%s)', task_id, type(exc).__name__)
