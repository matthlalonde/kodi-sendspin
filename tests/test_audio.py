"""Unit tests for the audio pipeline / broadcaster (no network, no Kodi).

    python3 -m unittest discover -s tests -v
"""

import os
import struct
import sys
import threading
import time
import unittest
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "service.sendspin", "resources", "lib"))

from sendspin.audio import (AudioFormat, AudioPipeline, Broadcaster, WavStreamServer, apply_gain,  # noqa: E402
                            volume_to_gain)
from sendspin.clock import now_us  # noqa: E402


class FakeClock:
    """Server clock == local clock."""

    synced = True

    def server_to_local(self, ts):
        return ts


FMT = AudioFormat(44100, 2, 16)
CHUNK_US = 25_000


def chunk(value=1000):
    n = FMT.bytes_for_us(CHUNK_US) // 2
    return struct.pack("<%dh" % n, *([value] * n))


class Feeder(threading.Thread):
    """Pushes chunks timestamped ~1 s ahead of now, like Music Assistant does."""

    def __init__(self, pipeline, seconds, value=1000):
        super().__init__(daemon=True)
        self.pipeline, self.seconds, self.value = pipeline, seconds, value

    def run(self):
        t = now_us() + 1_000_000
        end = time.monotonic() + self.seconds
        while time.monotonic() < end:
            # stay ~1 s ahead of real time
            while t < now_us() + 1_000_000:
                self.pipeline.push(t, chunk(self.value))
                t += CHUNK_US
            time.sleep(0.01)


class Reader(threading.Thread):
    def __init__(self, url):
        super().__init__(daemon=True)
        self.url = url
        self.bytes = 0
        self.closed_at = None
        self.error = None

    def run(self):
        try:
            with urllib.request.urlopen(self.url, timeout=10) as r:
                r.read(44)
                while True:
                    b = r.read(4096)
                    if not b:
                        break
                    self.bytes += len(b)
        except Exception as exc:  # noqa: BLE001
            self.error = exc
        self.closed_at = time.monotonic()


class AudioTests(unittest.TestCase):
    def setUp(self):
        self.pipeline = AudioPipeline(FakeClock(), lead_ms=500)
        self.server = WavStreamServer(self.pipeline)
        self.server.start()

    def tearDown(self):
        self.server.stop()

    def test_bad_format_rejected(self):
        for args in ((0, 2, 16), (44100, 0, 16), (44100, 2, 12)):
            with self.assertRaises(ValueError):
                AudioFormat(*args)

    def test_queue_is_capped(self):
        p = AudioPipeline(FakeClock(), lead_ms=500, max_queue_bytes=100_000)
        p.start(FMT)
        far = now_us() + 3_600_000_000  # an hour ahead: never due
        for i in range(100):
            p.push(far + i * CHUNK_US, chunk())
        self.assertLessEqual(sum(len(c[1]) for c in p._chunks), 100_000)
        self.assertGreater(p.stats["dropped_full"], 0)

    def test_pump_survives_a_bad_stream(self):
        bad = AudioFormat(44100, 2, 16)
        bad.sample_rate = 0  # slip past validation to reach the pump
        self.pipeline.start(bad)
        self.pipeline.push(now_us() + 100_000, chunk())
        time.sleep(0.5)
        self.assertFalse(self.pipeline.active)  # the bad stream was dropped...
        self.assertTrue(self.server.broadcaster._thread.is_alive())  # ...and the pump lives on
        self.pipeline.start(FMT)
        feeder = Feeder(self.pipeline, 1.5)
        feeder.start()
        reader = Reader(self.server.url(self.pipeline.generation))
        reader.start()
        feeder.join()
        self.pipeline.end()
        reader.join(5)
        self.assertGreater(reader.bytes, 0)

    def test_reader_start_position(self):
        b = Broadcaster(self.pipeline)
        b._fmt = FMT
        t0, n = 10_000_000, FMT.bytes_for_us(1_000_000)
        b._ring.append((0, bytes(n), t0))
        b._end = n
        self.assertEqual(b._start_position(t0 - 200_000), (0, FMT.bytes_for_us(200_000)))  # silence first
        self.assertEqual(b._start_position(t0 + 300_000), (FMT.bytes_for_us(300_000), 0))
        self.assertEqual(b._start_position(t0 + 2_000_000), (n, 0))

    def test_early_reader_gets_silence_until_audio_is_due(self):
        gen, _ = self.pipeline.start(FMT)
        self.server.broadcaster.start_skew_us = 200_000  # Kodi takes 200 ms to start
        due = now_us() + 1_000_000
        for i in range(8):
            self.pipeline.push(due + i * CHUNK_US, chunk())
        with urllib.request.urlopen(self.server.url(gen), timeout=10) as r:
            r.read(44)
            data = r.read(FMT.bytes_for_us(1_000_000))
        silence_us = FMT.duration_us(len(data) - len(data.lstrip(b"\0")))
        # released 500 ms early, then the reader aims 200 ms ahead: ~300 ms of silence
        self.assertAlmostEqual(silence_us, 300_000, delta=60_000)
        b = self.server.broadcaster
        self.assertAlmostEqual(b.play_time_of(b.reader_starts[-1] + len(data) - len(data.lstrip(b"\0"))),
                               due, delta=2_000)
        self.pipeline.end()

    def test_gain(self):
        pcm = struct.pack("<4h", 1000, -1000, 32767, -32768)
        self.assertEqual(apply_gain(pcm, 2, 1.0), pcm)
        self.assertEqual(apply_gain(pcm, 2, 0.0), bytes(8))
        half = struct.unpack("<4h", apply_gain(pcm, 2, 0.5))
        self.assertEqual(half[0], 500)
        self.assertAlmostEqual(volume_to_gain(50, False), 0.25)
        self.assertEqual(volume_to_gain(80, True), 0.0)

    def test_realtime_rate_and_close_on_end(self):
        gen, _ = self.pipeline.start(FMT)
        Feeder(self.pipeline, 3).start()
        reader = Reader(self.server.url(gen))
        reader.start()
        time.sleep(3)
        self.pipeline.end()
        t_end = time.monotonic()
        reader.join(5)
        self.assertIsNotNone(reader.closed_at, "HTTP stream did not close after stream end")
        self.assertLess(reader.closed_at - t_end, 2.0)
        # first audio plays at +1.0 s and is released 0.5 s early, after 0.5 s of silence
        # (the reader starts at "now"); after 3 s we hold audio up to +3.5 s => ~3.0 s.
        # More would mean we dumped the buffer too early.
        seconds = reader.bytes / (44100 * 4)
        self.assertGreater(seconds, 2.8)
        self.assertLess(seconds, 3.4)

    def test_two_readers_both_get_audio(self):
        gen, _ = self.pipeline.start(FMT)
        Feeder(self.pipeline, 3).start()
        r1 = Reader(self.server.url(gen))
        r1.start()
        time.sleep(1)
        r2 = Reader(self.server.url(gen))  # e.g. Kodi's player opening after its probe
        r2.start()
        time.sleep(2)
        self.pipeline.end()
        r1.join(5)
        r2.join(5)
        self.assertGreater(r1.bytes, 44100 * 4 * 2)
        self.assertGreater(r2.bytes, 44100 * 4 * 1)

    def test_only_connected_readers_count_for_sync(self):
        gen, _ = self.pipeline.start(FMT)
        Feeder(self.pipeline, 2).start()
        player = urllib.request.urlopen(self.server.url(gen), timeout=10)
        player.read(1000)
        time.sleep(0.1)
        with urllib.request.urlopen(self.server.url(gen), timeout=10) as tag:  # Kodi's tag reader
            tag.read(1000)
        b = self.server.broadcaster
        deadline = time.monotonic() + 2
        while len(b.reader_starts) > 1 and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(len(b.reader_starts), 1)
        player.close()
        self.pipeline.end()

    def test_continuous_start_keeps_generation(self):
        gen, cont = self.pipeline.start(FMT)
        self.assertFalse(cont)
        Feeder(self.pipeline, 1.5).start()
        reader = Reader(self.server.url(gen))
        reader.start()
        time.sleep(1.5)
        gen2, cont2 = self.pipeline.start(FMT, continuous=True)
        self.assertTrue(cont2)
        self.assertEqual(gen, gen2)
        self.pipeline.end()
        reader.join(5)

    def test_silence_stream_needs_no_audio_stream(self):
        url = self.server.silence_url(1)
        req = urllib.request.Request(url, method="HEAD")
        with urllib.request.urlopen(req, timeout=5) as r:
            self.assertEqual(r.status, 200)
        with urllib.request.urlopen(url, timeout=5) as r:
            self.assertEqual(r.read(4), b"RIFF")
            r.read(40)
            data = r.read(FMT.bytes_for_us(500_000))
        self.assertTrue(data and not data.strip(b"\0"))

    def test_ended_stream_returns_404(self):
        gen, _ = self.pipeline.start(FMT)
        self.pipeline.end()
        with self.assertRaises(urllib.error.HTTPError):
            urllib.request.urlopen(self.server.url(gen), timeout=5)


if __name__ == "__main__":
    unittest.main()
