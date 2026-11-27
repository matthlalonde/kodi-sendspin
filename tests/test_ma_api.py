"""Music Assistant's web API (lyrics, party mode), LRC lyrics and the QR encoder.

    python3 -m unittest tests.test_ma_api -v
"""

import json
import os
import queue
import sys
import threading
import time
import unittest
import zlib

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "service.sendspin", "resources", "lib"))

from sendspin import ma_api, qr  # noqa: E402
from sendspin.lyrics import Lyrics  # noqa: E402
from sendspin.websocket import OP_TEXT, WebSocketClosed  # noqa: E402

PLAYER = "q9HSYcGI6-FpIz_rgj4qOBh5YGWD6dOXk7co9BT5jjQ"
TRACK = {"media_type": "track", "name": "Uniforme", "item_id": "1", "provider": "library"}
LRC = "[00:01.00]first\n[00:03.50]second"


def queue_with(item_id, name="Uniforme"):
    return {"queue_id": "up1234", "current_item": {"queue_item_id": item_id, "media_item": dict(TRACK, name=name)}}


class FakeMA:
    """Answers API commands like Music Assistant 2.10; records what was asked."""

    def __init__(self, token="good", party_url=None, party_queue="up1234"):
        self.token, self.party_url, self.party_queue = token, party_url, party_queue
        self.commands = []
        self.ws = None

    def __call__(self, url):
        self.ws = FakeWs(self)
        return self.ws

    def answer(self, msg):
        name, args = msg["command"], msg.get("args") or {}
        self.commands.append(name)
        if name == "auth":
            if args.get("token") != self.token:
                return {"error_code": 23, "details": "Invalid token"}
            return {"result": {"authenticated": True}}
        if name == "player_queues/get_active_queue":
            return {"result": queue_with("a") if args.get("player_id") == PLAYER else None}
        if name == "metadata/get_track_lyrics":
            return {"result": [None, LRC] if args["track"]["name"] == "Uniforme" else ["plain words", None]}
        if name == "party/url":
            return {"result": self.party_url}
        if name == "party/player":
            return {"result": self.party_queue}
        return {"error_code": 12, "details": "Invalid command"}

    def event(self, event, object_id=None, data=None):
        self.ws.inbox.put(json.dumps({"event": event, "object_id": object_id, "data": data}))


class FakeWs:
    def __init__(self, server):
        self.server = server
        self.inbox = queue.Queue()
        self.closed = False

    def connect(self):
        self.inbox.put(json.dumps({"server_id": "x", "server_version": "2.10.13", "name": "Music Assistant"}))

    def recv(self):
        while not self.closed:
            try:
                return OP_TEXT, self.inbox.get(timeout=0.05)
            except queue.Empty:
                continue
        raise WebSocketClosed("closed")

    def send_text(self, text):
        msg = json.loads(text)
        self.inbox.put(json.dumps(dict(self.server.answer(msg), message_id=msg["message_id"])))

    def abort(self):
        self.closed = True


class Events(ma_api.Listener):
    def __init__(self):
        self.lyrics, self.party, self.errors = [], [], []

    def on_lyrics(self, name, plain, lrc):
        self.lyrics.append((name, plain, lrc))

    def on_party(self, url):
        self.party.append(url)

    def on_api_error(self, reason):
        self.errors.append(reason)


def wait_for(check, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.02)
    return False


class APITest(unittest.TestCase):
    def _api(self, server):
        events = Events()
        api = ma_api.MusicAssistantAPI("https://music.example.org", "good", PLAYER, events, ws_factory=server)
        api.start()
        self.addCleanup(api.stop)
        return api, events

    def test_ws_url(self):
        self.assertEqual(ma_api.ws_url("https://music.example.org"), "wss://music.example.org/ws")
        self.assertEqual(ma_api.ws_url("10.15.0.30"), "ws://10.15.0.30:8095/ws")
        self.assertEqual(ma_api.ws_url("http://ma.lan:8095/"), "ws://ma.lan:8095/ws")

    def test_lyrics_for_the_current_track(self):
        server = FakeMA()
        api, events = self._api(server)
        self.assertTrue(wait_for(lambda: events.lyrics))
        self.assertEqual(events.lyrics, [("Uniforme", None, LRC)])
        self.assertEqual(api.queue_id, "up1234")
        server.event("queue_updated", "up1234", queue_with("a"))  # same track: nothing new
        server.event("queue_updated", "other", queue_with("z", "Elsewhere"))  # another queue
        server.event("queue_updated", "up1234", queue_with("b", "Next song"))
        self.assertTrue(wait_for(lambda: len(events.lyrics) == 2))
        self.assertEqual(events.lyrics[1], ("Next song", "plain words", None))
        self.assertEqual(server.commands.count("metadata/get_track_lyrics"), 2)

    def test_party_mode_for_our_queue_only(self):
        server = FakeMA(party_url="https://music.example.org/?join=AB12")
        _, events = self._api(server)
        self.assertTrue(wait_for(lambda: events.party))
        self.assertEqual(events.party, ["https://music.example.org/?join=AB12"])
        server.party_queue = "someone-else"
        server.event("providers_updated")
        self.assertTrue(wait_for(lambda: len(events.party) == 2))
        self.assertEqual(events.party[1], None)

    def test_regrouping_looks_up_the_queue_again(self):
        server = FakeMA()
        _, events = self._api(server)
        self.assertTrue(wait_for(lambda: events.lyrics))
        server.event("player_updated", PLAYER, {"synced_to": "leader"})
        server.event("player_updated", PLAYER, {"synced_to": "leader"})  # unchanged: no lookup
        self.assertTrue(wait_for(lambda: server.commands.count("player_queues/get_active_queue") == 2))
        time.sleep(0.2)
        self.assertEqual(server.commands.count("player_queues/get_active_queue"), 2)

    def test_bad_token_stops_and_reports(self):
        server = FakeMA(token="other")
        api, events = self._api(server)
        self.assertTrue(wait_for(lambda: events.errors))
        self.assertEqual(events.errors, ["auth"])
        api._thread.join(2)
        self.assertFalse(api._thread.is_alive())


class LyricsTest(unittest.TestCase):
    def test_synced(self):
        ly = Lyrics(lrc="[ar:AqME]\n[00:10.00]one\n[00:05.50][00:20.00]chorus\n[01:02.3]end")
        self.assertTrue(ly.synced)
        self.assertEqual(ly.times, [5500, 10000, 20000, 62300])
        self.assertEqual(ly.lines, ["chorus", "one", "chorus", "end"])
        self.assertEqual(ly.index_at(0), -1)
        self.assertEqual(ly.index_at(10500), 1)
        self.assertEqual(ly.index_at(99000), 3)

    def test_around_skips_breaks(self):
        ly = Lyrics(lrc="[00:01.00]one\n[00:02.00]\n[00:03.00]two\n[00:04.00]\n[00:05.00]three")
        self.assertEqual(ly.around(500), ("", "", "one"))  # before the first line: a preview
        self.assertEqual(ly.around(1500), ("", "one", "two"))
        self.assertEqual(ly.around(2500), ("one", Lyrics.BREAK, "two"))
        self.assertEqual(ly.around(4500), ("two", Lyrics.BREAK, "three"))

    def test_offset_moves_lines_earlier(self):
        self.assertEqual(Lyrics(lrc="[offset:+500]\n[00:02.00]x").times, [1500])

    def test_plain(self):
        ly = Lyrics(plain="\n\nline one\n\nline two\n")
        self.assertFalse(ly.synced)
        self.assertEqual(ly.plain_text(), "line one\n\nline two")


class QRTest(unittest.TestCase):
    def test_picks_the_smallest_version(self):
        self.assertEqual(len(qr.encode("hi")), 21)  # version 1
        self.assertEqual(len(qr.encode("https://musicassistant.example.org/?join=AB12CD34")), 33)  # version 4
        with self.assertRaises(ValueError):
            qr.encode("x" * 500)

    def test_png(self):
        png = qr.to_png(qr.encode("hi"), scale=2, border=1)
        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
        start = png.index(b"IDAT") + 4
        raw = zlib.decompress(png[start:png.index(b"IEND") - 8])
        self.assertEqual(len(raw), (21 + 2) * 2 * (1 + (21 + 2) * 2))

    def test_matches_the_qrcode_library(self):
        try:
            import qrcode
        except ImportError:
            self.skipTest("qrcode not installed (only needed for this check)")
        for version in (1, 4, 7, 10, 15):
            room = qr._data_capacity(version) - (2 if version <= 9 else 3)
            text = ("https://example.org/?join=" + "A" * 400)[:room]
            for mask in range(8):
                ref = qrcode.QRCode(version=version, error_correction=qrcode.constants.ERROR_CORRECT_M,
                                    border=0, mask_pattern=mask)
                ref.add_data(text.encode(), optimize=0)
                ref.make(fit=False)
                want = [[1 if v else 0 for v in row] for row in ref.get_matrix()]
                self.assertEqual(qr.encode(text, version=version, mask=mask), want, (version, mask))


if __name__ == "__main__":
    unittest.main()
