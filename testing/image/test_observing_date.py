import io
import os
from datetime import date, datetime, timezone
from pathlib import Path
from queue import Queue
import tempfile
import time
from types import MethodType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from astropy.io import fits
import numpy

import indi_allsky.flask
from indi_allsky import constants
from indi_allsky.processing import ImageProcessor
from indi_allsky.utils import IndiAllSkyDateCalcs

# Module-level app objects are unused in these isolated tests.
with patch('indi_allsky.flask.create_app'):
    from indi_allsky.camera.indi import IndiClient
    from indi_allsky.image import ImageWorker


class ObservingDate(unittest.TestCase):
    def setUp(self):
        original = os.environ.get('TZ')
        self.addCleanup(self.restore_timezone, original)
        os.environ['TZ'] = 'Europe/London'
        time.tzset()
        self.dates = IndiAllSkyDateCalcs({'NIGHT_SUN_ALT_DEG': -6}, [51.7, 0.5, 0])

    @staticmethod
    def restore_timezone(value):
        if value is None:
            os.environ.pop('TZ', None)
        else:
            os.environ['TZ'] = value
        time.tzset()

    def test_dawn_dusk_and_no_mode_scheduler_call(self):
        dawn = datetime(2026, 11, 27, 7)
        dusk = datetime(2026, 11, 28, 17)
        self.assertEqual(self.dates.calcDayDate(dawn), date(2026, 11, 27))
        self.assertEqual(self.dates.calcDayDate(dawn, night=True), date(2026, 11, 26))
        self.assertEqual(self.dates.calcDayDate(dusk), date(2026, 11, 28))
        self.assertEqual(self.dates.calcDayDate(dusk, night=True), date(2026, 11, 28))
        self.assertEqual(self.dates.calcDayDate(dusk, night=False), date(2026, 11, 28))
        with patch.object(self.dates, 'calcDayDate', wraps=self.dates.calcDayDate) as classify:
            self.dates.getDayDate()
        self.assertEqual(classify.call_args.kwargs, {})

    def test_dst_fold_and_gap_at_actual_instants(self):
        for day, hour_before, hour_after in ((date(2026, 3, 29), 0, 2),
                                              (date(2026, 10, 25), 1, 1)):
            before, after = [datetime.fromtimestamp(datetime(day.year, day.month, day.day, h, 30,
                                                                tzinfo=timezone.utc).timestamp())
                             for h in (0, 1)]
            self.assertEqual((before.hour, after.hour), (hour_before, hour_after))
            self.assertNotEqual(before.astimezone().utcoffset(), after.astimezone().utcoffset())
            for instant in (before, after):
                self.assertEqual(self.dates.calcDayDate(instant, night=True), date(day.year, day.month, day.day - 1))

    def test_polar_solar_boundaries_keep_existing_keys(self):
        polar = IndiAllSkyDateCalcs({'NIGHT_SUN_ALT_DEG': -6}, [80.0, 0.5, 0])
        for month, night in ((6, False), (12, True)):
            for hour in (0, 6, 12, 18, 23):
                instant = datetime(2026, month, 21, hour)
                self.assertEqual(polar.calcDayDate(instant, night=night), polar.calcDayDate(instant))
        # At polar noon the Night grouping advances, even with unchanged capture mode.
        self.assertEqual(polar.calcDayDate(datetime(2026, 12, 21, 11), night=True), date(2026, 12, 20))
        self.assertEqual(polar.calcDayDate(datetime(2026, 12, 21, 13), night=True), date(2026, 12, 21))

    def test_dispatch_mode_survives_blob_and_queue_then_groups_outputs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            camera = SimpleNamespace(id=1, name='camera', uuid='fixture', owner='', location='',
                                     lensFocalLength=2, lensFocalRatio=2, data={})
            night_av = [0] * 10
            night_index = constants.NIGHT_NIGHT
            client = SimpleNamespace(night_av=night_av, _exposure_night=None, exposureStartTime=0,
                                     image_q=Queue(), camera_id=1, ccd_device=Mock(),
                                     indi_allsky_camera_name='camera', _filename_t=None,
                                     gain=1, binning=1, _expUtils=SimpleNamespace())
            for name in ('_snapshot_exposure_mode', '_frame_night', 'processBlob', 'setCcdExposure'):
                setattr(client, name, MethodType(getattr(IndiClient, name), client))
            pixels = numpy.zeros((8, 10, 3), dtype=numpy.uint8)
            buffer = io.BytesIO()
            hdu = fits.PrimaryHDU(pixels[:, :, 0])
            hdu.header['EXPTIME'] = 1.0
            hdu.header['GAIN'] = 1.0
            hdu.writeto(buffer)
            blob = Mock()
            blob.getblobdata.return_value = buffer.getvalue()
            processor = ImageProcessor.__new__(ImageProcessor)
            processor.night_av = night_av
            processor.config = {'TARGET_ADU': 90, 'TARGET_ADU_DAY': 100}
            processor._keogram_store_p = root / 'unused.npy'
            processor._max_bit_depth = 8
            processor._dateCalcs = self.dates
            processor._astrometric_data = {'moon_phase': 0}
            processor._camera_sqm_raw_mag = None
            worker = ImageWorker.__new__(ImageWorker)
            worker.image_dir = root
            worker.filename_t = 'ccd{0:d}_{1:s}.{2:s}'
            worker.config = {'IMAGE_FILE_TYPE': 'png', 'IMAGE_FILE_COMPRESSION': {'png': 1},
                             'DAYTIME_CAPTURE': True}
            worker.night_av = night_av
            worker.image_processor = processor
            worker._miscDb = Mock()
            worker._miscUpload = Mock()
            worker.next_save_fits_offset = 0
            for mode, receipt, day in ((True, datetime(2026, 11, 27, 7), date(2026, 11, 26)),
                                       (False, datetime(2026, 11, 28, 17), date(2026, 11, 28))):
                with self.subTest(mode=mode):
                    night_av[night_index] = int(mode)

                    def deliver(*args, **kwargs):
                        night_av[night_index] = int(not mode)
                        with patch('indi_allsky.camera.indi.datetime', wraps=datetime) as clock:
                            clock.now.return_value = receipt
                            client.processBlob(blob)

                    client.set_number = deliver
                    client.setCcdExposure(1, 1, 1, timeout=3)
                    queued = client.image_q.get_nowait()
                    path = Path(queued['filename'])
                    self.addCleanup(path.unlink, missing_ok=True)
                    self.assertIs(queued['night'], mode)
                    frame = processor._add(path, 1, 1, 1, datetime.fromtimestamp(queued['exp_time']),
                                           queued['exp_elapsed'], camera, night=queued['night'])
                    self.addCleanup(frame.hdulist.close)
                    self.assertIs(frame.night, mode)
                    self.assertEqual(frame.day_date, day)
                    self.assertEqual(frame.exp_date, receipt)
                    processor.image = pixels
                    worker.next_save_fits_time = 0
                    worker.write_fit(frame, camera)
                    worker.write_panorama_img(pixels, frame, camera)
                    _, archived = worker.write_img(pixels, frame, camera)
                    key = day.strftime('%Y%m%d')
                    period = 'night' if mode else 'day'
                    self.assertEqual(archived.relative_to(root).parts[1:4], ('exposures', key, period))
                    for call, product in ((worker._miscDb.addFitsImage, 'fits'),
                                          (worker._miscDb.addPanoramaImage, 'panoramas')):
                        filename, _, metadata = call.call_args.args
                        self.assertEqual(filename.parts[1:4], (product, key, period))
                        self.assertIs(metadata['night'], mode)
                        self.assertEqual(metadata['dayDate'], key)
            client._exposure_night = None
            night_av[night_index] = 1
            self.assertIs(client._frame_night(), True)


if __name__ == '__main__':
    unittest.main()
