"""Pausing keeps Kodi paused on Now Playing, a cleared queue closes it; display-only mode.

    python3 -m unittest tests.test_pause_hold -v
"""

import os
import sys
import threading
import time
import types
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
        self.paused = False

    def pause(self):
        self.pauses += 1
        self.paused = not self.paused


class _BridgeTest(unittest.TestCase):
    def setUp(self):
        real = kodi_bridge.xbmc.getCondVisibility
        kodi_bridge.xbmc.getCondVisibility = lambda condition: self.b.player.paused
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
        b.display_only = b._display_playing = False
        b._display_n = 0
        b._current_url, b._last_play_call = "http://127.0.0.1/stream/1.wav", -100.0
        self.b = b


class PauseHoldTest(_BridgeTest):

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



class DisplayOnlyTest(_BridgeTest):
    """The group's state, not an audio stream, drives Kodi."""

    def setUp(self):
        super().setUp()
        b = self.b
        b.display_only = True
        b.PAUSE_SETTLE_S = 0.0
        b.started = []
        b._start_kodi = lambda url, n: b.started.append(url)
        b.http = types.SimpleNamespace(silence_url=lambda n: "silence-%d" % n,
                                       broadcaster=types.SimpleNamespace(wait_readers_closed=lambda t: True))
        b.is_our_item = lambda: bool(b.started) and not b.stopped
        b.other_media_playing = lambda: False
        b.OPEN_NOW_PLAYING_S = 0.0
        self.addCleanup(kodi_bridge.xbmcgui.CURRENT_WINDOW.__setitem__, 0, 10000)

    def test_group_playing_shows_now_playing(self):
        self.b.on_group({"playback_state": "playing"})
        self.b.on_group({"playback_state": "playing"})  # repeated update: no second start
        self.assertEqual(self.b.started, ["silence-1"])

    def test_pause_then_resume_unpauses_kodi(self):
        self.b.on_group({"playback_state": "playing"})
        self.b.metadata = PAUSED
        self.b.on_group({"playback_state": "stopped"})
        self.assertTrue(self.b._holding)
        self.assertEqual(self.b.player.pauses, 1)
        self.b.on_group({"playback_state": "playing"})
        self.assertEqual(self.b.player.pauses, 2)  # unpaused, not restarted
        self.assertEqual(self.b.started, ["silence-1"])

    def test_queue_end_closes_now_playing(self):
        self.b.on_group({"playback_state": "playing"})
        self.b.metadata = QUEUE_END
        self.b.on_group({"playback_state": "stopped"})
        self.assertEqual(self.b.stopped, [True])

    def test_opens_now_playing_from_home_only(self):
        self.b.OPEN_NOW_PLAYING_S = 0.0
        kodi_bridge.xbmc.EVENTS.clear()
        kodi_bridge.xbmcgui.CURRENT_WINDOW[0] = 10025  # browsing a menu
        self.b.on_group({"playback_state": "playing"})
        time.sleep(0.1)
        self.assertNotIn(("builtin", "ActivateWindow(visualisation)"), kodi_bridge.xbmc.EVENTS)
        kodi_bridge.xbmcgui.CURRENT_WINDOW[0] = 10000  # Home
        self.b._open_now_playing()
        self.assertIn(("builtin", "ActivateWindow(visualisation)"), kodi_bridge.xbmc.EVENTS)

    def test_party_link_becomes_a_qr_image(self):
        import tempfile
        folder = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, folder)
        real = kodi_bridge.profile_dir
        kodi_bridge.profile_dir = lambda: folder
        self.addCleanup(setattr, kodi_bridge, "profile_dir", real)
        shown = []
        self.b.overlay = types.SimpleNamespace(set_qr=lambda path, caption: shown.append(path))
        self.b.on_party("https://music.example.org/?join=AB12")
        self.assertTrue(shown[0].endswith(".png") and os.path.exists(shown[0]))
        with open(shown[0], "rb") as f:
            self.assertEqual(f.read(8), b"\x89PNG\r\n\x1a\n")
        self.b.on_party(None)
        self.assertEqual(shown[1], None)

    def test_speaker_mode_ignores_group_state(self):
        self.b.display_only = False
        self.b.on_group({"playback_state": "playing"})
        self.assertEqual(self.b.started, [])


if __name__ == "__main__":
    unittest.main()
