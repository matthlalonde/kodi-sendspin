"""Auto-sync remembers its correction and applies it at the next stream start (fake Kodi).

    python3 -m unittest tests.test_auto_sync -v
"""

import os
import shutil
import sys
import tempfile
import threading
import types
import unittest

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, "fakekodi"))
sys.path.insert(0, os.path.join(HERE, "..", "service.sendspin", "resources", "lib"))

import kodi_bridge  # noqa: E402


class _Pipeline:
    generation = 1

    def __init__(self):
        self.adjusted = []

    def adjust_output(self, delta_us):
        self.adjusted.append(delta_us)


class LearnedTrimTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        real = kodi_bridge.profile_dir
        kodi_bridge.profile_dir = lambda: self.dir
        self.addCleanup(setattr, kodi_bridge, "profile_dir", real)

    def _bridge(self, lead_ms=3000):
        b = kodi_bridge.Bridge.__new__(kodi_bridge.Bridge)
        b._lock = threading.Lock()
        b._lead_ms = lead_ms
        b.pipeline = _Pipeline()
        b.http = types.SimpleNamespace(broadcaster=types.SimpleNamespace(start_skew_us=None))
        b._sync_gen, b._sync_since, b._sync_samples, b._sync_last = None, 0.0, [], 0.0
        b._learned_us = b._load_learned_trim()
        b._stream_trim_us = 0
        b._stream_start_us = None
        return b

    @staticmethod
    def _skew(b):
        return b.http.broadcaster.start_skew_us

    def _learn(self, b, error_ms):
        b.output_error_ms = lambda: error_ms
        b.SYNC_SETTLE_S = 0.0
        b._auto_sync()  # first call only notes the generation
        for _ in range(5):
            b._auto_sync()

    def test_correction_is_remembered_and_applied_at_next_start(self):
        first = self._bridge()
        first._apply_learned_trim()
        self.assertEqual(self._skew(first), 0)  # nothing learned yet
        self._learn(first, +365.0)
        self.assertEqual(first.pipeline.adjusted, [365_000])  # Kodi late: drop audio

        again = self._bridge()  # e.g. after a Kodi restart
        again._apply_learned_trim()
        self.assertEqual(self._skew(again), 365_000)  # Kodi's reader starts 365 ms ahead
        self.assertEqual(again.pipeline.adjusted, [])

    def test_early_kodi_starts_behind(self):
        self._learn(self._bridge(), -80.0)
        b = self._bridge()
        b._apply_learned_trim()
        self.assertEqual(self._skew(b), -80_000)

    def test_later_streams_average_with_what_was_learned(self):
        b = self._bridge()
        self._learn(b, +440.0)  # first stream: taken as is
        b._apply_learned_trim()  # next stream starts 440 ms ahead...
        b.pipeline.generation = 2
        self._learn(b, +220.0)  # ...Kodi was slower this time: it needed 660 ms
        self.assertEqual(self._bridge()._learned_us, 550_000)

    def test_other_lead_setting_starts_fresh(self):
        self._learn(self._bridge(lead_ms=3000), +365.0)
        b = self._bridge(lead_ms=2000)
        b._apply_learned_trim()
        self.assertEqual(self._skew(b), 0)

    def test_bad_file_is_ignored(self):
        with open(os.path.join(self.dir, kodi_bridge.Bridge.SYNC_FILE), "w") as f:
            f.write("{not json")
        self.assertEqual(self._bridge()._learned_us, 0)


if __name__ == "__main__":
    unittest.main()
