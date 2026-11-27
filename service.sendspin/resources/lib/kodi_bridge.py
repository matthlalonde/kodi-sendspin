"""Glue between the Sendspin client and Kodi's player / GUI."""

import json
import logging
import os
import queue
import socket
import threading
import time
import urllib.parse
import uuid
from zlib import crc32 as zlib_crc

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

from sendspin import __version__
from sendspin.audio import AudioPipeline, WavStreamServer
from sendspin.client import MODE_AUTO, MODE_LEGACY, MODE_SECURE, Listener, SendspinClient
from sendspin.clock import ClockSync, now_us
from sendspin.discovery import discover, reachable
from sendspin.identity import Identity
from sendspin.lyrics import Lyrics
from sendspin.ma_api import MusicAssistantAPI
from sendspin.ma_api import Listener as APIListener
from sendspin.qr import encode as qr_encode
from sendspin.qr import to_png

ADDON = xbmcaddon.Addon()
ADDON_ID = ADDON.getAddonInfo("id")
ICON = ADDON.getAddonInfo("icon")
log = logging.getLogger("sendspin.kodi")


class KodiLogHandler(logging.Handler):
    """Route Python logging into kodi.log."""

    def __init__(self, debug):
        super().__init__()
        self.debug = debug

    def emit(self, record):
        if record.levelno >= logging.ERROR:
            level = xbmc.LOGERROR
        elif self.debug:
            level = xbmc.LOGINFO  # opt-in via the add-on's debug setting, no global debug mode needed
        else:
            level = xbmc.LOGDEBUG
        xbmc.log("[%s] %s: %s" % (ADDON_ID, record.name, self.format(record)), level)


def setup_logging(debug):
    root = logging.getLogger("sendspin")
    root.handlers[:] = [KodiLogHandler(debug)]
    root.setLevel(logging.DEBUG if debug else logging.INFO)
    root.propagate = False


def _setting_str(key):
    try:
        return ADDON.getSettingString(key).strip()
    except Exception:  # noqa: BLE001 - very old Kodi
        return (ADDON.getSetting(key) or "").strip()


def _setting_bool(key, default):
    try:
        return ADDON.getSettingBool(key)
    except Exception:  # noqa: BLE001
        return default


def _setting_int(key, default):
    try:
        return ADDON.getSettingInt(key)
    except Exception:  # noqa: BLE001
        return default


def profile_dir():
    profile = xbmcvfs.translatePath(ADDON.getAddonInfo("profile"))
    os.makedirs(profile, exist_ok=True)
    return profile


def identity():
    """Keypair (the encrypted wire's client id) and pairings, in the add-on profile folder."""
    return Identity(profile_dir())


CONNECTION_MODES = {0: MODE_AUTO, 1: MODE_SECURE, 2: MODE_LEGACY}


def client_id():
    """Stable per-installation id for the legacy wire, stored in the add-on profile folder."""
    path = os.path.join(profile_dir(), "client_id")
    try:
        with open(path) as f:
            cid = f.read().strip()
            if cid:
                return cid
    except OSError:
        pass
    cid = "kodi-" + uuid.uuid4().hex[:12]
    with open(path, "w") as f:
        f.write(cid)
    return cid


def device_name():
    name = _setting_str("player_name")
    if name:
        return name
    friendly = xbmc.getInfoLabel("System.FriendlyName")
    if friendly and "System.FriendlyName" not in friendly:
        return friendly
    return "Kodi (%s)" % socket.gethostname()


def L(string_id):
    return ADDON.getLocalizedString(string_id)


def notify(message, ms=4000):
    if _setting_bool("notifications", True):
        # sound=False: never make a noise, even for toasts
        xbmcgui.Dialog().notification(ADDON.getAddonInfo("name"), message, ICON, ms, False)


class SendspinPlayer(xbmc.Player):
    """Kodi player that knows which item is ours and reports user actions."""

    def __init__(self, bridge):
        super().__init__()
        self.bridge = bridge

    def onPlayBackPaused(self):  # noqa: N802
        if self.bridge.is_our_item() and not self.bridge.took_own_toggle():
            self.bridge.user_action("pause")

    def onPlayBackResumed(self):  # noqa: N802
        if self.bridge.is_our_item() and not self.bridge.took_own_toggle():
            self.bridge.user_action("play")

    def onPlayBackStopped(self):  # noqa: N802
        self.bridge.on_kodi_stopped()

    def onPlayBackEnded(self):  # noqa: N802
        self.bridge.on_kodi_ended()

    def onPlayBackError(self):  # noqa: N802
        self.bridge.on_kodi_ended()


def _sentinel_number(path):
    """The stream number in a sentinel URL (``/ctl/next/3.wav`` -> 3), or None."""
    try:
        return int((path or "").rsplit("/", 1)[-1].split(".")[0])
    except ValueError:
        return None


def ma_token():
    """The Music Assistant API token: the setting, else ma_token.txt in the add-on's data folder."""
    token = _setting_str("ma_token")
    if token:
        return token
    try:
        with open(os.path.join(profile_dir(), "ma_token.txt"), encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


class Bridge(Listener, APIListener):
    """Owns pipeline + HTTP server + Sendspin client and drives Kodi."""

    SKIP_DEDUP_S = 2.0  # Kodi's probe + open of one sentinel arrive well within this

    def __init__(self):
        self.clock = ClockSync()
        self._lead_ms = _setting_int("lead_ms", 3000)
        self.pipeline = AudioPipeline(
            self.clock,
            lead_ms=self._lead_ms,
            static_delay_ms=_setting_int("static_delay_ms", 0),
        )
        timeline = None
        if os.environ.get("SENDSPIN_TIMELINE"):  # sync measurement (dev only), into special://temp
            timeline = os.path.join(xbmcvfs.translatePath("special://temp"), "sendspin_timeline")
        self.http = WavStreamServer(self.pipeline, timeline_dir=timeline)
        self.player = SendspinPlayer(self)
        self.client = None
        self.url_prefix = None
        self._current_url = None
        self._expect_stop = False
        self._lock = threading.Lock()
        self.metadata = {}
        self._restarts = []
        self._output_running = False
        self._last_skip_path = None
        self._last_skip_at = 0.0
        self._last_play_call = 0.0
        self.display_only = False  # set at start(): show the group's Now Playing, play no audio
        self._display_playing = False  # display only: our group is playing
        self._display_n = 0  # display only: silence stream number, like a generation
        self._holding = False  # Kodi is paused on our track because Music Assistant paused
        self._own_toggle = False  # the next pause/resume event is ours, not the user's
        self._refusals = 0  # in a row, reset on connect
        self._told_refused = False
        self._sync_gen, self._sync_since, self._sync_samples, self._sync_last = None, 0.0, [], 0.0
        self._learned_us = self._load_learned_trim()  # remembered correction for a new stream
        self._stream_trim_us = 0  # correction applied to the current stream so far
        self._stream_start_us = None  # what this stream started with (None: nothing learned)
        self._queue = queue.Queue()
        self._worker_thread = threading.Thread(target=self._worker, name="sendspin-kodi", daemon=True)
        self.api = None  # Music Assistant's web API: lyrics and party mode
        self.overlay = None
        self._lyrics = None  # (track name, Lyrics) for the current track
        self._told_api = set()  # API errors already shown

    # -- lifecycle ---------------------------------------------------------
    def start(self, server_url):
        self._worker_thread.start()
        self.http.set_control_callback(self.on_remote_skip)
        self.http.start()
        self.url_prefix = "http://127.0.0.1:%d/stream/" % self.http.port
        ident = identity()
        mode = CONNECTION_MODES.get(_setting_int("connection", 0), MODE_AUTO)
        self.display_only = _setting_bool("display_only", False)
        self.client = SendspinClient(
            server_url, client_id(), device_name(), self.pipeline, self,
            version=__version__, product="Kodi %s" % xbmc.getInfoLabel("System.BuildVersion").split(" ")[0],
            identity=ident, mode=mode, unpaired_access=_setting_bool("unpaired_access", True),
            display_only=self.display_only,
        )
        log.info("starting: name=%r id=%s legacy id=%s mode=%s%s url=%s http=%s", self.client.name,
                 ident.client_id, self.client.client_id, mode, " display only" if self.display_only else "",
                 server_url, self.url_prefix)
        self.client.start()
        self._start_api(server_url, self.client.client_id if mode == MODE_LEGACY else ident.client_id)

    def _start_api(self, server_url, player_id):
        token = ma_token()
        if not token or not (_setting_bool("show_lyrics", True) or _setting_bool("show_party_qr", True)):
            return
        address = _setting_str("ma_url") or urllib.parse.urlparse(server_url).hostname
        import overlay  # Kodi-only module, kept out of the bridge's import for the tests
        self.overlay = overlay.Overlay(ADDON.getAddonInfo("path"), self._track_position_ms,
                                       lambda: self.metadata.get("title"))
        self.overlay.start()
        self.api = MusicAssistantAPI(address, token, player_id, self)
        log.info("Music Assistant API at %s for player %s", self.api.url, player_id)
        self.api.start()

    def stop(self):
        if self.api:
            self.api.stop()
        if self.overlay:
            self.overlay.stop()
        if self.client:
            self.client.stop()
        self._stop_kodi_player()
        self._queue.put(None)
        self.http.stop()

    # -- helpers -----------------------------------------------------------
    def is_our_item(self):
        try:
            return self.player.isPlaying() and self.player.getPlayingFile().startswith(self.url_prefix or "\x00")
        except RuntimeError:
            return False

    def other_media_playing(self):
        try:
            return self.player.isPlaying() and not self.is_our_item()
        except RuntimeError:
            return False

    def _listitem(self, url):
        md = self.metadata
        title = md.get("title") or L(30203)
        li = xbmcgui.ListItem(label=title, path=url, offscreen=True)
        li.setMimeType("audio/wav")
        li.setContentLookup(False)
        tag = li.getMusicInfoTag()
        tag.setTitle(title)
        if md.get("artist"):
            tag.setArtist(md["artist"])
        if md.get("album"):
            tag.setAlbum(md["album"])
        if md.get("album_artist"):
            tag.setAlbumArtist(md["album_artist"])
        if md.get("year"):
            tag.setYear(int(md["year"]))
        if md.get("track"):
            tag.setTrack(int(md["track"]))
        progress = md.get("progress") or {}
        if progress.get("track_duration"):
            tag.setDuration(int(progress["track_duration"] // 1000))
        art = md.get("artwork_url")
        if art:
            li.setArt({"thumb": art, "icon": art, "fanart": art, "album.thumb": art})
        tag.setComment(L(30204) % (self.client.server_name if self.client else L(30203)))
        lyrics = self._lyrics
        if lyrics and (lyrics[0] or "").casefold() == title.casefold() and hasattr(tag, "setLyrics"):
            tag.setLyrics(lyrics[1].plain_text())  # for skins and lyrics add-ons
        return li

    @staticmethod
    def _sentinel(action, url):
        label = L(30205) if action == "next" else L(30206)
        li = xbmcgui.ListItem(label=label, path=url, offscreen=True)
        li.setMimeType("audio/wav")
        li.setContentLookup(False)
        li.getMusicInfoTag().setTitle(label)
        return li

    def on_remote_skip(self, action, path=None):
        """HTTP thread: Kodi opened a sentinel -> skip in MA; MA then restarts our stream.

        Kodi waits for this answer on its main thread, so decide at once and never block."""
        number = _sentinel_number(path)
        current = self._display_n if self.display_only else self.pipeline.generation
        if number is not None and (number != current or not (self._source_active() or self._holding)):
            # Kodi moved to the sentinel by itself (our stream ended or failed), not a button press
            log.info("ignoring Kodi's %s entry for stream %d (now %d, %s)", action, number, current,
                     "playing" if self._source_active() else "stopped")
            return
        with self._lock:
            # Kodi opens a playlist item twice (probe + open) within a moment: one press = one skip
            now = time.monotonic()
            if path is not None and path == self._last_skip_path and now - self._last_skip_at < self.SKIP_DEDUP_S:
                return
            self._last_skip_path, self._last_skip_at = path, now
        log.info("Kodi %s button -> Music Assistant", action)
        with self._lock:
            self._expect_stop = True
            self._last_play_call = time.monotonic()  # Kodi will stop/err on the sentinel: not a user stop
        if self.client:  # in the background: a slow server must not stall Kodi
            self._skip_thread = threading.Thread(target=self.client.send_controller, args=(action,),
                                                 name="sendspin-skip", daemon=True)
            self._skip_thread.start()

    def _play_generation(self, generation):
        if _setting_bool("yield_to_video", True) and self.other_media_playing():
            log.info("Kodi is busy with other media - not taking over playback")
            return
        url = self.http.url(generation)
        # Kodi's play()/stop() block while PAPlayer closes the previous stream; closing it
        # needs our Python HTTP thread, so never call them while a reader is still open.
        if not self.http.broadcaster.wait_readers_closed(3.0):
            log.warning("previous stream still has readers - starting anyway")
        if self.pipeline.generation != generation or not self.pipeline.active:
            log.info("generation %d is stale - not starting Kodi", generation)
            return
        if _setting_bool("yield_to_video", True) and self.other_media_playing():
            log.info("other media started while waiting - not taking over playback")
            return
        self._start_kodi(url, generation)

    def _start_kodi(self, url, generation):
        # Playing over our paused track unpauses Kodi: that resume is ours, not the user's.
        # Never call Kodi while holding our lock: Kodi may be waiting on us (deadlock).
        unpausing = self._holding and xbmc.getCondVisibility("Player.Paused")
        with self._lock:
            self._own_toggle = unpausing
            self._holding = False
            self._current_url = url
            self._expect_stop = True  # play() stops the previous item first
            self._last_play_call = time.monotonic()
        log.info("Kodi play %s", url)
        if _setting_bool("remote_skip", True):
            # [previous-sentinel, live stream, next-sentinel]: Kodi's Next/Previous buttons
            # move to a sentinel, whose URL tells us to skip in Music Assistant.
            playlist = xbmc.PlayList(xbmc.PLAYLIST_MUSIC)
            playlist.clear()
            for action, item_url in (("previous", self.http.control_url("previous", generation)),
                                     (None, url),
                                     ("next", self.http.control_url("next", generation))):
                li = self._listitem(url) if action is None else self._sentinel(action, item_url)
                playlist.add(item_url, li)
            self.player.play(playlist, startpos=1)
        else:
            self.player.play(url, self._listitem(url))
        self._output_running = True

    def _stop_kodi_player(self):
        try:
            playing = self.player.isPlaying()
            current = self.player.getPlayingFile() if playing else ""
        except RuntimeError:
            playing, current = False, ""
        ours = current.startswith(self.url_prefix or "\x00")
        # Kodi reports an empty file while its HTTP reader is reconnecting - still ours.
        if playing and (ours or (current == "" and self._current_url)):
            log.info("stopping Kodi playback (%s)", current or "reconnecting")
            with self._lock:
                self._expect_stop = True
            self.player.stop()

    # -- Sendspin events (client thread) ------------------------------------
    # Never call Kodi from the client thread: Player.play() blocks while Kodi opens
    # our HTTP stream, which would stall the WebSocket reader and make the server
    # drop the connection. Events are queued to the Kodi worker thread instead.
    def output_running(self):
        return self._output_running

    def on_connected(self, server_name):
        self._refusals = 0
        self._post(notify, L(30200) % server_name)

    def on_refused(self, reason, legacy):
        # In Automatic mode one refusal is expected (the client then tries the other wire).
        self._refusals += 1
        automatic = self.client is not None and self.client.mode == MODE_AUTO
        if self._told_refused or (automatic and self._refusals < 2):
            return
        self._told_refused = True
        self._post(notify, L(30209) if legacy else L(30210) % reason, 10000)

    def on_paired(self, server_name):
        self._post(notify, L(30207) % server_name)

    def on_unpaired(self, server_name):
        self._post(notify, L(30208) % server_name)

    def on_disconnected(self):
        self._holding = self._display_playing = False
        self._post(self._stop_kodi_player)

    def on_stream_start(self, fmt, generation, continuous=False):
        if continuous:
            log.info("continuing Kodi playback across stream start (generation %d)", generation)
            self._post(self._refresh_infotag)
        else:
            self._apply_learned_trim()
            self._post(self._play_generation, generation)

    def _source_active(self):
        """Music Assistant is playing to us: our audio stream, or (display only) our group."""
        return self.pipeline.active or self._display_playing

    def on_group(self, payload):
        """Display only: the group's playback state starts and ends Now Playing."""
        if not self.display_only:
            return
        playing = payload.get("playback_state") == "playing"
        was, self._display_playing = self._display_playing, playing
        if playing and not was:
            self._post(self._play_display)
        elif was and not playing:
            self.on_stream_end()

    OPEN_NOW_PLAYING_S = 2.0

    def _play_display(self):
        """Show the group's track on Now Playing over a silent local stream."""
        if not self._display_playing:
            return
        if self.is_our_item():
            if self._holding:  # resumed: unpause Kodi rather than restarting the stream
                self._holding = False
                if xbmc.getCondVisibility("Player.Paused"):
                    with self._lock:
                        self._own_toggle = True
                    self.player.pause()
            self._refresh_infotag()
            return
        if _setting_bool("yield_to_video", True) and self.other_media_playing():
            log.info("Kodi is busy with other media - not showing Now Playing")
            return
        self._display_n += 1
        self._start_kodi(self.http.silence_url(self._display_n), self._display_n)
        # Display only: Now Playing is the point. Open it, but only from the Home screen
        # (never pull someone out of a menu they are browsing). It needs playback started.
        threading.Timer(self.OPEN_NOW_PLAYING_S, self._post, args=(self._open_now_playing,)).start()

    def _open_now_playing(self):
        if xbmcgui.getCurrentWindowId() == 10000 and self.is_our_item():
            log.info("display only: opening Now Playing")
            xbmc.executebuiltin("ActivateWindow(visualisation)")

    def on_stream_clear(self, generation):
        pass  # same Kodi stream continues; queued audio was dropped by the pipeline

    # A pause in Music Assistant ends the stream, then sends the track info frozen
    # (speed 0) right after. Wait that long before telling a pause from a stop.
    PAUSE_SETTLE_S = 0.5

    def _ma_paused(self):
        """Music Assistant holds a track at a position (pause), rather than having stopped."""
        md = self.metadata or {}
        progress = md.get("progress") or {}
        return bool(md.get("title")) and progress.get("playback_speed") == 0 \
            and (progress.get("track_progress") or 0) > 0

    def on_stream_end(self):
        def _end():
            time.sleep(self.PAUSE_SETTLE_S)
            if self._source_active():
                return  # a new stream already started
            if self._hold_paused():
                return
            # The HTTP stream is closed by the pump, so Kodi reaches end-of-stream and stops on
            # its own. Only fall back to Player.stop() once all readers are gone (no deadlock).
            with self._lock:
                self._current_url = None
                self._expect_stop = True
            if self.http.broadcaster.wait_readers_closed(5.0):
                time.sleep(0.5)
            if self._source_active():
                return
            self._stop_kodi_player()
        self._post(_end)

    def _hold_paused(self):
        """Music Assistant paused: pause Kodi on our track so Now Playing stays up."""
        if not (_setting_bool("keep_paused", True) and self._ma_paused() and self.is_our_item()):
            return False
        if self._holding:
            return True  # the client reports a stream end twice
        if not xbmc.getCondVisibility("Player.Paused"):
            with self._lock:
                self._own_toggle = True
            self.player.pause()
        self._holding = True
        log.info("Music Assistant paused - keeping Kodi paused on the track")
        return True

    def _release_hold(self):
        """The paused track is gone (stopped, queue cleared): stop Kodi as for a stop."""
        if not self._holding or self._source_active():
            return
        self._holding = False
        log.info("Music Assistant stopped - closing Kodi's paused track")
        with self._lock:
            self._current_url = None
            self._expect_stop = True
        self._stop_kodi_player()

    def took_own_toggle(self):
        with self._lock:
            own, self._own_toggle = self._own_toggle, False
        return own

    def on_metadata(self, metadata):
        self.metadata = metadata
        self._post(self._refresh_infotag)
        if self._holding and not self._ma_paused():
            self._post(self._release_hold)

    def on_volume(self, volume, muted):
        log.info("volume=%s muted=%s", volume, muted)

    # -- Music Assistant API (its own threads) ---------------------------------
    def _track_position_ms(self):
        """Where the current track is now, from the Sendspin metadata (None when unknown)."""
        md = self.metadata or {}
        progress = md.get("progress") or {}
        at, now = md.get("timestamp"), self.clock.server_now()
        if progress.get("track_progress") is None or at is None or now is None:
            return None
        speed = (progress.get("playback_speed") or 0) / 1000.0
        return progress["track_progress"] + (now - at) / 1000.0 * speed

    def on_lyrics(self, name, plain, lrc):
        lyrics = Lyrics(plain, lrc) if (plain or lrc) else None
        self._lyrics = (name, lyrics) if lyrics else None
        if self.overlay and _setting_bool("show_lyrics", True):
            self.overlay.set_lyrics(name, lyrics)
        self._post(self._refresh_infotag)

    def on_party(self, url):
        if not (self.overlay and _setting_bool("show_party_qr", True)):
            return
        if not url:
            self.overlay.set_qr(None, None)
            return
        # a new file name per link: Kodi caches images by path
        path = os.path.join(profile_dir(), "party-%08x.png" % zlib_crc(url.encode("utf-8")))
        if not os.path.exists(path):
            for old in os.listdir(profile_dir()):
                if old.startswith("party-") and old.endswith(".png"):
                    os.remove(os.path.join(profile_dir(), old))
            with open(path, "wb") as f:
                f.write(to_png(qr_encode(url), scale=8, border=2))
        log.info("party mode on: showing the guest QR code for %s", url)
        self.overlay.set_qr(path, L(30215))

    def on_api_error(self, reason):
        if reason in self._told_api:
            return
        self._told_api.add(reason)
        self._post(notify, L(30216) if reason == "auth" else L(30217) % self.api.url, 10000)

    # -- Kodi worker -------------------------------------------------------------
    def _post(self, fn, *args):
        self._queue.put((fn, args))

    def _worker(self):
        while True:
            item = self._queue.get()
            if item is None:
                return
            fn, args = item
            try:
                fn(*args)
            except Exception:  # noqa: BLE001
                log.exception("Kodi worker error in %s", getattr(fn, "__name__", fn))

    def _refresh_infotag(self):
        if self.is_our_item():
            try:
                self.player.updateInfoTag(self._listitem(self.player.getPlayingFile()))
            except (RuntimeError, AttributeError) as exc:  # updateInfoTag needs Kodi 20+
                log.debug("updateInfoTag failed: %s", exc)

    # -- Kodi events ----------------------------------------------------------
    def user_action(self, command):
        if self.client:
            self.client.send_controller(command)

    def _stop_is_ours(self):
        log.debug("stop check: expect_stop=%s since_play=%.1fs", self._expect_stop,
                  time.monotonic() - self._last_play_call)
        with self._lock:
            expected = self._expect_stop or (time.monotonic() - self._last_play_call) < 4.0
            self._expect_stop = False
        return expected

    def on_kodi_stopped(self):
        expected = self._stop_is_ours()
        was_running = self._output_running
        self._output_running = False
        with self._lock:
            ours = self._current_url is not None
        log.debug("Kodi stopped: expected=%s was_running=%s ours=%s active=%s", expected, was_running,
                  ours, self.pipeline.active)
        holding, self._holding = self._holding, False
        if ours and was_running and not expected and (self._source_active() or holding):
            log.info("user stopped playback in Kodi - asking Music Assistant to stop")
            self.user_action("stop")
            with self._lock:
                self._current_url = None

    def on_kodi_ended(self):
        """Kodi hit end-of-stream / an error on our live stream: restart, don't stop MA."""
        self._stop_is_ours()
        self._output_running = False
        with self._lock:
            ours = self._current_url is not None
        if not (ours and self._source_active()):
            return
        now = time.monotonic()
        self._restarts = [t for t in self._restarts if now - t < 60] + [now]
        if len(self._restarts) > 5:
            log.error("Kodi keeps ending the stream - giving up until the next stream")
            return
        log.warning("Kodi ended our live stream unexpectedly - restarting playback")
        if self.display_only:
            threading.Timer(0.5, self._post, args=(self._play_display,)).start()
        else:
            threading.Timer(0.5, self._post, args=(self._play_generation, self.pipeline.generation)).start()

    def output_error_ms(self):
        """How late (ms, +) Kodi's output is vs the Sendspin timeline, from Player.getTime()."""
        b = self.http.broadcaster
        if not b.reader_starts or self.pipeline.fmt is None:
            return None
        try:
            pos_s = self.player.getTime()
        except RuntimeError:
            return None
        now = now_us()
        fmt = self.pipeline.fmt
        offset = b.reader_starts[-1] + fmt.bytes_for_us(int(pos_s * 1_000_000))
        intended = b.play_time_of(offset)
        if intended is None:
            return None
        return (now - intended) / 1000.0

    SYNC_SETTLE_S = 3.0  # let Kodi's player settle after (re)starting
    SYNC_THRESHOLD_MS = 35.0  # Player.getTime() jitters by about ±10-15 ms
    SYNC_INTERVAL_S = 5.0

    # Kodi's startup delay is about the same for every stream on a given device, so the
    # correction auto-sync ends up with is remembered (per lead setting) and applied
    # when Kodi's reader starts. Auto-sync then only trims what is left.
    SYNC_FILE = "sync.json"

    def _load_learned_trim(self):
        try:
            with open(os.path.join(profile_dir(), self.SYNC_FILE), encoding="utf-8") as f:
                data = json.load(f)
            trim = int(data["trim_us"])
            if data.get("lead_ms") == self._lead_ms and abs(trim) <= self._lead_ms * 1000:
                return trim
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return 0

    def _save_learned_trim(self):
        try:
            with open(os.path.join(profile_dir(), self.SYNC_FILE), "w", encoding="utf-8") as f:
                json.dump({"lead_ms": self._lead_ms, "trim_us": self._learned_us}, f)
        except OSError as exc:
            log.debug("could not save sync correction: %s", exc)

    def _apply_learned_trim(self):
        """New stream (the pipeline reset its correction): start Kodi's reader at the last
        stream's correction, so Kodi's output starts in sync."""
        with self._lock:
            self._stream_trim_us = 0
            if _setting_bool("auto_sync", True):
                self._stream_trim_us = self._learned_us
            skew = self._stream_trim_us
            self._stream_start_us = skew or None
        self.http.broadcaster.start_skew_us = skew
        if skew:
            log.info("applying the last sync correction (%+d ms)", skew // 1000)

    def _auto_sync(self):
        """Measure Kodi's output vs the Sendspin timeline and nudge it into place."""
        if not _setting_bool("auto_sync", True):
            return
        gen = self.pipeline.generation
        now = time.monotonic()
        if self._sync_gen != gen:
            self._sync_gen, self._sync_since, self._sync_samples, self._sync_last = gen, now, [], 0.0
            return
        if now - self._sync_since < self.SYNC_SETTLE_S:
            return
        err = self.output_error_ms()
        if err is None:
            return
        self._sync_samples = (self._sync_samples + [err])[-5:]
        log.debug("sync: Kodi output is %+.0f ms vs timeline", err)
        if len(self._sync_samples) < 5 or now - self._sync_last < self.SYNC_INTERVAL_S:
            return
        median = sorted(self._sync_samples)[2]
        if abs(median) >= self.SYNC_THRESHOLD_MS:
            self.pipeline.adjust_output(int(median * 1000))
            with self._lock:
                self._stream_trim_us += int(median * 1000)
                start = self._stream_start_us
                # Kodi's startup varies by ~200 ms between plays: average with what we knew.
                self._learned_us = self._stream_trim_us if start is None \
                    else (start + self._stream_trim_us) // 2
            self._save_learned_trim()
            self._sync_last = now
            self._sync_samples = []
            self._sync_since = now  # wait for Kodi to settle again before re-measuring

    @property
    def connected(self):
        return bool(self.client and self.client.connected)

    def tick(self):
        """Called ~1/s from the service loop."""
        if self.client is None:
            return
        ours = self.is_our_item()
        if ours:
            self._auto_sync()
            with self._lock:
                # our item is up and settled: from now on a stop is the user's
                if time.monotonic() - self._last_play_call > 4.0:
                    self._expect_stop = False
        self._output_running = ours
        busy = _setting_bool("yield_to_video", True) and self.other_media_playing()
        self.client.set_available(not busy)


def normalise_server_url(text):
    """'host', 'host:port', 'host/path' or a full ws:// URL -> ws://host:port/path."""
    text = text.strip()
    if "://" not in text:
        text = "ws://" + text
    try:
        parts = urllib.parse.urlsplit(text)
        host = parts.hostname
        port = parts.port or 8927
    except ValueError:  # e.g. "ws://[::1" or a port that is not a number
        return None
    if not host:
        return None
    if ":" in host:
        host = "[%s]" % host  # IPv6 literal
    path = parts.path if parts.path not in ("", "/") else "/sendspin"
    return "ws://%s:%d%s" % (host, port, path)


def resolve_server_url():
    url = _setting_str("server_url")
    if url:
        return normalise_server_url(url)
    try:
        servers = discover()
    except Exception:  # noqa: BLE001 - discovery must never stop the service
        log.exception("discovery failed")
        servers = []
    if servers:
        log.info("discovered %s", servers)
        for server in servers:
            if reachable(server):
                return server["url"]
            log.info("skipping unreachable %s", server["url"])
    return None
