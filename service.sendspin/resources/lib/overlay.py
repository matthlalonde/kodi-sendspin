"""Lyrics and the party-mode QR code over Kodi's Now Playing screen.

Our own dialog (resources/skins/Default/1080i/script-sendspin-overlay.xml) is shown
modeless on top of Now Playing, so the remote keeps working. Its labels read
Window(Home).Property(Sendspin.*), which this module keeps up to date.
"""

import logging
import threading

import xbmcgui

log = logging.getLogger("sendspin.overlay")

NOW_PLAYING = 12006  # WINDOW_VISUALISATION: the music Now Playing screen
HOME = 10000
XML = "script-sendspin-overlay.xml"
TICK_S = 0.2
PROPS = ("Sendspin.Lyrics", "Sendspin.Lyrics.Previous", "Sendspin.Lyrics.Current", "Sendspin.Lyrics.Next",
         "Sendspin.PartyQR", "Sendspin.PartyCaption")


class Overlay:
    """``position_ms()``: track position heard now (None when unknown); ``title()``: current title."""

    def __init__(self, addon_path, position_ms, title):
        self._addon_path = addon_path
        self._position_ms = position_ms
        self._title = title
        self._lock = threading.Lock()
        self._lyrics = None  # (track name, Lyrics)
        self._qr = None  # (png path, caption)
        self._dialog = None
        self._props = {}
        self._home = xbmcgui.Window(HOME)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="sendspin-overlay", daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._thread.join(2)
        self._close()
        for name in PROPS:
            self._home.clearProperty(name)

    def set_lyrics(self, name, lyrics):
        with self._lock:
            self._lyrics = (name, lyrics) if lyrics is not None and lyrics.synced else None

    def set_qr(self, path, caption):
        with self._lock:
            self._qr = (path, caption) if path else None

    # -- drawing -------------------------------------------------------------
    def _run(self):
        while not self._stop.wait(TICK_S):
            try:
                self._tick()
            except Exception:  # noqa: BLE001 - drawing must never take the service down
                log.exception("overlay update failed")

    def _tick(self):
        with self._lock:
            lyrics, qr = self._lyrics, self._qr
        if lyrics is not None and (lyrics[0] or "").casefold() != (self._title() or "").casefold():
            lyrics = None  # lyrics for another track (the new one is on its way)
        lines = self._lines(lyrics[1]) if lyrics is not None else None
        self._set("Sendspin.Lyrics", "1" if lines else "")
        prev_line, line, next_line = lines or ("", "", "")
        self._set("Sendspin.Lyrics.Previous", prev_line)
        self._set("Sendspin.Lyrics.Current", line)
        self._set("Sendspin.Lyrics.Next", next_line)
        self._set("Sendspin.PartyQR", qr[0] if qr else "")
        self._set("Sendspin.PartyCaption", qr[1] if qr else "")
        if xbmcgui.getCurrentWindowId() == NOW_PLAYING and (lines or qr):
            if self._dialog is None:
                self._dialog = xbmcgui.WindowXMLDialog(XML, self._addon_path, "Default", "1080i")
                self._dialog.show()
        else:
            self._close()

    def _lines(self, lyrics):
        pos = self._position_ms()
        if pos is None:
            return None
        return lyrics.around(pos)

    def _set(self, name, value):
        if self._props.get(name) != value:
            self._props[name] = value
            self._home.setProperty(name, value)

    def _close(self):
        dialog, self._dialog = self._dialog, None
        if dialog is not None:
            dialog.close()
