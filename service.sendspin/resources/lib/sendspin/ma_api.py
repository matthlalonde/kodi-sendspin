"""Music Assistant's own web API, for what Sendspin does not carry: lyrics and party mode.

Connects to ``<web address>/ws`` with a long-lived token (MA: Settings > Profile > Security),
finds the queue our player shows, and reports to the listener:

    on_lyrics(name, plain, lrc)   for the queue's current track (lyrics may be None)
    on_party(url)           the party-mode guest link while party mode plays to our queue, else None
    on_api_error(reason)    "auth" (bad token), or "unreachable"

One reader thread receives; one worker thread sends commands and waits for their results,
so a slow command never blocks the reader.
"""

import json
import logging
import queue
import threading
import time
from urllib.parse import urlparse, urlunparse

from .websocket import OP_TEXT, WebSocket, WebSocketError

log = logging.getLogger(__name__)

ERR_AUTH = (20, 23)  # authentication required, invalid token
COMMAND_TIMEOUT_S = 15.0
RETRY_S = (5, 15, 30, 60)


def ws_url(web_address):
    """``http(s)://host[:port]`` (or a bare host) -> the API websocket URL."""
    text = web_address.strip()
    if "://" not in text:
        text = "http://" + text
    u = urlparse(text)
    scheme = {"https": "wss", "wss": "wss"}.get(u.scheme, "ws")
    netloc = u.netloc if (u.port or scheme == "wss") else "%s:8095" % u.hostname
    return urlunparse((scheme, netloc, "/ws", "", "", ""))


class APIError(Exception):
    def __init__(self, code, details):
        super().__init__("%s: %s" % (code, details))
        self.code = code


class Listener:
    def on_lyrics(self, name, plain, lrc):
        pass

    def on_party(self, url):
        pass

    def on_api_error(self, reason):
        pass


class MusicAssistantAPI:
    def __init__(self, web_address, token, player_id, listener=None, ws_factory=WebSocket):
        self.url = ws_url(web_address)
        self._token = token
        self.player_id = player_id
        self.listener = listener or Listener()
        self._ws_factory = ws_factory
        self._ws = None
        self._stop = threading.Event()
        self._thread = None
        self._pending = {}  # message_id -> [Event, response]
        self._next_id = 0
        self._lock = threading.Lock()
        self._jobs = queue.Queue()
        self.queue_id = None
        self._item_id = None
        self._party_url = None
        self._lyrics_for = None
        self._grouping = None  # (synced_to, active_group, active_source) of our player
        self._party_checked = 0.0
        self._fatal = None  # an auth error from the worker, raised by the reader

    # -- lifecycle ---------------------------------------------------------
    def start(self):
        self._thread = threading.Thread(target=self._run, name="sendspin-ma-api", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._jobs.put(None)
        ws = self._ws
        if ws is not None:
            ws.abort()

    def _run(self):
        attempt = 0
        while not self._stop.is_set():
            try:
                self._session()
                attempt = 0
            except APIError as exc:
                if exc.code in ERR_AUTH:
                    log.error("Music Assistant API: the token was refused")
                    self.listener.on_api_error("auth")
                    return  # a new token means new settings, which restart us
                log.warning("Music Assistant API error: %s", exc)
            except (OSError, WebSocketError, ValueError) as exc:
                log.info("Music Assistant API unreachable at %s: %s", self.url, exc)
                if attempt == 1:
                    self.listener.on_api_error("unreachable")
            self._set_party(None)
            attempt += 1
            self._stop.wait(RETRY_S[min(attempt, len(RETRY_S)) - 1])

    def _session(self):
        ws = self._ws_factory(self.url)
        ws.connect()
        self._ws = ws
        worker = threading.Thread(target=self._work, name="sendspin-ma-api-work", daemon=True)
        try:
            info = self._recv_json(ws)  # server info comes first, before auth
            log.info("Music Assistant API: %s %s", info.get("name"), info.get("server_version"))
            self._jobs = queue.Queue()
            worker.start()
            self._jobs.put(self._login)
            while not self._stop.is_set():
                msg = self._recv_json(ws)
                if "event" in msg:
                    self._jobs.put(lambda m=msg: self._on_event(m))
                elif "message_id" in msg:
                    self._resolve(msg)
        finally:
            self._jobs.put(None)
            self._ws = None
            ws.abort()
            with self._lock:
                for slot in self._pending.values():
                    slot[0].set()
            if self._fatal is not None:
                fatal, self._fatal = self._fatal, None
                raise fatal

    @staticmethod
    def _recv_json(ws):
        while True:
            op, data = ws.recv()
            if op == OP_TEXT:
                msg = json.loads(data)
                if isinstance(msg, dict):
                    return msg

    def _work(self):
        jobs = self._jobs
        while True:
            job = jobs.get()
            if job is None:
                return
            try:
                job()
            except APIError as exc:
                if exc.code in ERR_AUTH:
                    self._fatal = exc
                    ws = self._ws
                    if ws is not None:
                        ws.abort()
                    return
                log.warning("Music Assistant API: %s", exc)
            except (OSError, WebSocketError, TimeoutError) as exc:
                log.debug("Music Assistant API command failed: %s", exc)
            except Exception:  # noqa: BLE001 - one bad reply must not stop the session
                log.exception("Music Assistant API worker error")

    # -- commands ------------------------------------------------------------
    def command(self, name, **args):
        ws = self._ws
        if ws is None:
            raise WebSocketError("not connected")
        with self._lock:
            self._next_id += 1
            mid = str(self._next_id)
            slot = [threading.Event(), None]
            self._pending[mid] = slot
        ws.send_text(json.dumps({"message_id": mid, "command": name, "args": args}))
        try:
            if not slot[0].wait(COMMAND_TIMEOUT_S) or slot[1] is None:
                raise TimeoutError("%s: no reply" % name)
        finally:
            with self._lock:
                self._pending.pop(mid, None)
        msg = slot[1]
        if "error_code" in msg:
            raise APIError(msg.get("error_code"), msg.get("details"))
        return msg.get("result")

    def _resolve(self, msg):
        with self._lock:
            slot = self._pending.get(str(msg["message_id"]))
        if slot is None:
            return
        if msg.get("partial"):  # a listing in chunks: keep them together
            slot.append(msg.get("result") or [])
            return
        if len(slot) > 2:
            msg = dict(msg, result=[x for part in slot[2:] for x in part] + list(msg.get("result") or []))
        slot[1] = msg
        slot[0].set()

    # -- state -------------------------------------------------------------
    def _login(self):
        self.command("auth", token=self._token)
        log.info("Music Assistant API: signed in")
        self._refresh_queue()
        self._refresh_party()

    def _refresh_queue(self):
        q = self.command("player_queues/get_active_queue", player_id=self.player_id)
        self._on_queue(q)

    def _on_queue(self, q):
        queue_id = q.get("queue_id") if isinstance(q, dict) else None
        if queue_id != self.queue_id:
            log.info("Music Assistant API: our queue is %s", queue_id)
            self.queue_id = queue_id
        item = (q or {}).get("current_item") or {}
        item_id = item.get("queue_item_id")
        if item_id == self._lyrics_for:
            return
        self._lyrics_for = item_id
        track = item.get("media_item")
        if not isinstance(track, dict) or track.get("media_type") != "track":
            self.listener.on_lyrics(None, None, None)
            return
        result = self.command("metadata/get_track_lyrics", track=track) or [None, None]
        plain, lrc = (list(result) + [None, None])[:2]
        log.info("Music Assistant API: lyrics for %r: %s", track.get("name"),
                 "synced" if lrc else "plain" if plain else "none")
        self.listener.on_lyrics(track.get("name"), plain, lrc)

    PARTY_CHECK_S = 10.0  # queue updates come often: check party mode at most this often

    def _refresh_party(self, force=True):
        now = time.monotonic()
        if not force and now - self._party_checked < self.PARTY_CHECK_S:
            return
        self._party_checked = now
        try:
            url = self.command("party/url")
            party_queue = self.command("party/player") if url else None
        except APIError as exc:
            if exc.code in ERR_AUTH:
                raise
            log.debug("party mode check: %s", exc)  # error 12: the party plugin is not loaded
            url = party_queue = None
        log.debug("party mode check: link %s, party queue %s, our queue %s",
                  "set" if url else "none", party_queue, self.queue_id)
        self._set_party(url if url and party_queue and party_queue == self.queue_id else None)

    def _set_party(self, url):
        if url != self._party_url:
            log.info("Music Assistant API: party mode %s", "on" if url else "off")
            self.listener.on_party(url)
            self._party_url = url  # only once shown: a failure is tried again on the next check

    def _on_event(self, msg):
        event, object_id, data = msg.get("event"), msg.get("object_id"), msg.get("data")
        if event == "queue_updated":
            if object_id == self.queue_id:
                self._on_queue(data)
            self._refresh_party(force=False)  # "auto" party mode follows whichever queue plays
        elif event == "player_updated" and object_id == self.player_id and isinstance(data, dict):
            grouping = (data.get("synced_to"), data.get("active_group"), data.get("active_source"))
            if grouping != self._grouping:  # regrouped: we may show another queue now
                self._grouping = grouping
                self._refresh_queue()
                self._refresh_party()
        elif event in ("providers_updated", "core_state_updated"):
            self._refresh_party()
