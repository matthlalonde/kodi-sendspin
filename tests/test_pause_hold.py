"""Music Assistant pausing keeps Kodi paused on Now Playing; a stop or cleared queue closes it.

    python3 -m unittest tests.test_pause_hold -v
"""

import os
import sys
import threading
import unittest

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, "fakekodi"))
sys.path.insert(0, os.path.join(HERE, "..", "service.sendspin", "resources", "lib"))

import kodi_bridge  # noqa: E402

TRACK = {"title": "Uniforme", "artist": "AqME"}
PAUSED = dict(TRACK, progress={"track_progress": 10311, "track_duration": 201000, "playback_speed": 0})
PLAYING = dict(TRACK, progress={"track_progress": 8329, "track_duration": 201000, "playback_speed": 1000})
QUEUE_END = dict(TRACK, progress={"track_progress": 0, "track_duration": 201000, "playback_speed": 0})


class _Player:
    def __init__(self):
        self.pauses = 0

    def pause(self):
        self.pauses += 1


class PauseHoldTest(unittest.TestCase):
    def setUp(self):
        real = kodi_bridge.xbmc.getCondVisibility
        kodi_bridge.xbmc.getCondVisibility = lambda condition: False
        self.addCleanup(setattr, kodi_bridge.xbmc, "getCondVisibility", real)
        b = kodi_bridge.Bridge.__new__(kodi_bridge.Bridge)
        b._lock = threading.Lock()
        b.metadata = {}
        b.pipeline = type("P", (), {"active": False})()
        b.player = _Player()
        b.is_our_item = lambda: True
        b._post = lambda fn, *args: fn(*args)  # run Kodi work inline
        b._refresh_infotag = lambda: None
        b.stopped, b.sent = [], []
        b._stop_kodi_player = lambda: b.stopped.append(True)
        b.user_action = b.sent.append
        b._holding = b._own_toggle = b._expect_stop = b._output_running = False
        b._current_url, b._last_play_call = "http://127.0.0.1/stream/1.wav", -100.0
        self.b = b

    def test_pause_holds_kodi_paused(self):
        self.b.on_metadata(PAUSED)
        self.assertTrue(self.b._hold_paused())
        self.assertEqual(self.b.player.pauses, 1)
        self.assertTrue(self.b._hold_paused())  # the second stream end: no second pause
        self.assertEqual(self.b.player.pauses, 1)
        self.assertTrue(self.b.took_own_toggle())  # our own pause is not sent back to MA
        self.assertFalse(self.b.took_own_toggle())  # but the user's next one is

    def test_queue_end_is_not_a_pause(self):
        for md in ({}, PLAYING, QUEUE_END):
            self.b.metadata = md
            self.assertFalse(self.b._hold_paused(), md)
        self.assertEqual(self.b.player.pauses, 0)

    def test_cleared_queue_closes_the_paused_track(self):
        self.b.on_metadata(PAUSED)
        self.b._hold_paused()
        self.b.on_metadata(PAUSED)  # repeated frozen state: keep holding
        self.assertEqual(self.b.stopped, [])
        self.b.on_metadata({})  # MA cleared the queue
        self.assertEqual(self.b.stopped, [True])
        self.assertFalse(self.b._holding)

    def test_resume_keeps_the_new_stream(self):
        self.b.on_metadata(PAUSED)
        self.b._hold_paused()
        self.b.pipeline.active = True  # MA resumed: a new stream started...
        self.b.on_metadata(PLAYING)  # ...then the moving track info arrives
        self.assertEqual(self.b.stopped, [])

    def test_user_stop_while_paused_stops_music_assistant(self):
        self.b.on_metadata(PAUSED)
        self.b._hold_paused()
        self.b._output_running = True
        self.b.on_kodi_stopped()
        self.assertEqual(self.b.sent, ["stop"])


if __name__ == "__main__":
    unittest.main()
