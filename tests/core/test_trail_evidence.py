"""Synthetic files and an in-memory database only."""
import hashlib
import os
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from sqlalchemy import Column, Integer, String, Boolean, Date, JSON, create_engine, text
from sqlalchemy.orm import Session, declarative_base

from indi_allsky.starTrails import StarTrailGenerator
from indi_allsky.trailEvidence import KEY, matched_frames, public_trail_data, save_trail_evidence


class Still(declarative_base()):
    __tablename__ = 'startrail'
    id = Column(Integer, primary_key=True)
    filename = Column(String)
    camera_id = Column(Integer)
    dayDate = Column(Date)
    night = Column(Boolean)
    success = Column(Boolean)
    fileSize = Column(Integer)
    frames = Column(Integer)
    data = Column(JSON)


class TrailEvidenceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'still.jpg'
        self.engine = create_engine('sqlite://')
        self.addCleanup(self.engine.dispose)
        Still.metadata.create_all(self.engine)
        self.db = Session(self.engine)
        self.addCleanup(self.db.close)
        config = dict(IMAGE_FOLDER=tmp.name, IMAGE_FILE_TYPE='jpg', IMAGE_EXIF_PRIVACY=True,
                      IMAGE_FILE_COMPRESSION={'jpg': 90}, STARTRAILS_TIMELAPSE=False)
        self.g = StarTrailGenerator(config, skip_frames=1, mask={1: None})
        self.addCleanup(self.g.timelapse_tmpdir.cleanup)
        self.g.max_adu = 65
        self.g.min_stars = 0
        self.g.mask_threshold = 255
        self.g.latitude = self.g.longitude = 0.0
        self.frame(1)  # initial skip
        self.frame(2, adu=66)  # rejected

    def frame(self, i, adu=65, stars=0, stored=None):
        path = self.path.with_name(f'{i}.jpg')
        path.touch()
        stamp = datetime(2026, 1, 2, 0, 0, i, 125000, tzinfo=timezone.utc).timestamp()
        os.utime(path, (stamp, stamp))
        pixels = np.full((64, 64, 3), i, dtype=np.uint8)
        self.g.processImage(path, pixels, 1, adu, stars, frame_id=i, stored_stars=stored)

    def finish(self, fail=False, task_id=42):
        camera = SimpleNamespace(name='fixture', lensName='test', lensFocalLength=2, lensFocalRatio=2)
        self.g.finalize(self.path, camera)
        self.digest = hashlib.new('sha256', self.path.read_bytes()).hexdigest()
        self.public = dict(avg_stars=8)
        row = Still(filename=self.path.name, camera_id=7, dayDate=date(2026, 1, 1),
                    night=True, success=False, data=self.public)
        self.db.add(row)
        self.db.commit()
        if fail:
            self.db.execute(text("""CREATE TRIGGER reject_evidence BEFORE UPDATE OF data ON startrail
                                  BEGIN SELECT RAISE(ABORT, 'fixture'); END"""))
        row.frames = self.g.trail_count
        row.fileSize = self.path.stat().st_size
        row.success = True
        save_trail_evidence(self.db, row, self.path, task_id, self.g.contributors)
        self.db.commit()
        self.db.refresh(row)
        self.assertTrue(row.success)
        self.assertTrue(self.path.is_file())
        self.assertEqual(public_trail_data(row.data), self.public)
        self.assertNotIn(KEY, self.public)
        return row

    def test_exact_incorporations_and_private_storage(self):
        self.frame(3)
        self.frame(4, stars=7)
        self.frame(5, adu=80)
        row = self.finish()
        self.assertEqual(row.frames, 2)
        self.assertTrue(np.all(self.g.trail_image == 4))
        self.assertEqual(matched_frames(row, self.digest), [
            dict(image_id=3, mtime_utc='2026-01-02T00:00:03.125000+00:00', stars=0),
            dict(image_id=4, mtime_utc='2026-01-02T00:00:04.125000+00:00', stars=7)])
        self.assertEqual(row.data[KEY]['task_id'], 42)

    def test_regeneration_and_incomplete_evidence(self):
        self.frame(3)
        row = self.finish()
        self.assertIsNotNone(matched_frames(row, self.digest))
        for attr, changed in [('id', 99), ('filename', 'new.jpg'), ('camera_id', 3),
                              ('dayDate', date(2026, 1, 2)), ('frames', 2), ('success', False),
                              ('data', {}), ('data', {KEY: {}})]:
            with self.subTest(attr=attr), patch.object(row, attr, changed):
                self.assertIsNone(matched_frames(row, self.digest))
        self.assertIsNone(matched_frames(row, hashlib.sha256(b'replacement').hexdigest()))
        row.data[KEY]['frames'][0].pop('mtime_utc')
        self.assertIsNone(matched_frames(row, self.digest))

    def test_null_is_retained_and_holds(self):
        self.frame(3, stars=None)
        self.frame(4, stars=None, stored=0)
        row = self.finish()
        self.assertEqual([f['stars'] for f in row.data[KEY]['frames']], [None, 0])
        self.assertIsNone(matched_frames(row, self.digest))

    def test_replacement_with_identical_pixel_inputs(self):
        self.frame(3)
        first = self.finish()
        old_data = first.data
        self.path = self.path.with_name('regenerated.jpg')
        replacement = self.finish(task_id=43)
        self.assertNotEqual(first.id, replacement.id)
        self.assertEqual(replacement.data[KEY]['task_id'], 43)
        self.assertIsNotNone(matched_frames(replacement, self.digest))
        with patch.object(replacement, 'data', old_data):
            self.assertIsNone(matched_frames(replacement, self.digest))
        self.db.delete(first)
        self.db.commit()
        self.assertEqual(self.db.query(Still).count(), 1)
        self.assertIsNotNone(matched_frames(replacement, self.digest))

    def test_placeholder_has_no_contributors(self):
        row = self.finish()
        self.assertEqual(row.frames, 0)
        self.assertNotIn(KEY, row.data)
        self.assertIsNone(matched_frames(row, self.digest))

    def test_duplicate_inputs_hold(self):
        self.frame(3)
        self.frame(3)
        self.assertNotIn(KEY, self.finish().data)

    def test_write_failure_leaves_generation_intact(self):
        self.frame(3)
        row = self.finish(fail=True)
        self.assertNotIn(KEY, row.data)
        self.assertIsNone(matched_frames(row, self.digest))

    def test_hash_failure_leaves_generation_intact(self):
        self.frame(3)
        with patch('indi_allsky.trailEvidence.hashlib.sha256', side_effect=OSError('fixture')):
            self.assertNotIn(KEY, self.finish().data)
