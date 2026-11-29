import tempfile
import unittest
from pathlib import Path

import numpy

import indi_allsky.flask  # Initialise the normal application import order.
from indi_allsky.keogram import KeogramGenerator
from indi_allsky.processing import ImageProcessor


class KeogramColumns(unittest.TestCase):
    config = {'KEOGRAM_ANGLE': 0, 'REALTIME_KEOGRAM': {'MAX_ENTRIES': 3}}

    def frame(self, value):
        image = numpy.zeros((8, 10, 3), dtype=numpy.uint8)
        image[:, 5] = value
        return image

    def test_skip_then_append_genuine_columns(self):
        generator = KeogramGenerator(self.config, skip_frames=4)
        for timestamp in range(4):
            generator.processImage(self.frame(1), timestamp)
        self.assertIsNone(generator.keogram_data)
        for timestamp, value in ((4, 20), (5, 30)):
            frame = self.frame(value)
            generator.processImage(frame, timestamp)
            numpy.testing.assert_array_equal(generator.keogram_data[:, [-1]], frame[:, [5]])
            self.assertEqual(generator.keogram_data.shape[1], timestamp - 3)
        self.assertEqual(generator.timestamps, [4, 5])

    def test_realtime_caches_and_legacy_eviction(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def processor():
                p = ImageProcessor.__new__(ImageProcessor)
                p.config = self.config
                p.focus_mode = False
                p._keogram_gen = KeogramGenerator(self.config)
                p._keogram_store_p = root / 'data.npy'
                p._keogram_store_metadata_p = root / 'times.npy'
                return p

            p = processor()
            p.image = self.frame(20)
            p.realtimeKeogramUpdate()
            self.assertEqual(p.realtime_keogram_data.shape[1], 1)
            p.realtimeKeogramDataSave()
            pixels, times = p.realtimeKeogramDataLoad()
            numpy.testing.assert_array_equal(pixels, self.frame(20)[:, [5]])
            self.assertEqual(len(times), 1)

            p.realtime_keogram_data = numpy.concatenate((self.frame(99)[:, [5]], pixels), axis=1)
            p.realtimeKeogramDataSave()
            restored = processor()
            restored.image = self.frame(30)
            restored.realtimeKeogramUpdate()
            numpy.testing.assert_array_equal(restored.realtime_keogram_data[0, :, 0], [99, 20, 30])
            restored.image = self.frame(40)
            restored.realtimeKeogramUpdate()
            numpy.testing.assert_array_equal(restored.realtime_keogram_data[0, :, 0], [20, 30, 40])
            self.assertEqual(len(restored.realtime_keogram_timestamps), 3)
            self.assertTrue(p._keogram_store_p.exists())


if __name__ == '__main__':
    unittest.main()
