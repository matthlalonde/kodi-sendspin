"""LRC (synced) lyrics: parse them and find the line for a playback position."""

import bisect
import re

_TIME = re.compile(r"\[(\d+):(\d+(?:[.:]\d+)?)\]")
_OFFSET = re.compile(r"\[offset:\s*([+-]?\d+)\]", re.IGNORECASE)


class Lyrics:
    """Synced lines when MA has LRC lyrics, else the plain text as unsynced lines."""

    def __init__(self, plain=None, lrc=None):
        self.times, self.lines = [], []  # times in ms, sorted; empty times = not synced
        if lrc:
            self._parse(lrc)
        if not self.lines and (plain or lrc):
            lines = [line.strip() for line in _TIME.sub("", plain or lrc).splitlines()]
            while lines and not lines[0]:
                lines.pop(0)
            while lines and not lines[-1]:
                lines.pop()
            self.lines = lines

    @property
    def synced(self):
        return bool(self.times)

    def _parse(self, lrc):
        m = _OFFSET.search(lrc)
        offset = int(m.group(1)) if m else 0  # positive = lyrics earlier
        rows = []
        for raw in lrc.splitlines():
            stamps = _TIME.findall(raw)
            if not stamps:
                continue
            text = _TIME.sub("", raw).strip()
            for minutes, seconds in stamps:
                ms = int(minutes) * 60_000 + int(float(seconds.replace(":", ".")) * 1000) - offset
                rows.append((max(0, ms), text))
        rows.sort(key=lambda r: r[0])
        self.times = [t for t, _ in rows]
        self.lines = [text for _, text in rows]

    def plain_text(self):
        return "\n".join(self.lines)

    def index_at(self, position_ms):
        """Index of the line sung at ``position_ms`` (-1 before the first line)."""
        return bisect.bisect_right(self.times, position_ms) - 1

    BREAK = "\u266a"  # shown for an empty (instrumental) line

    def around(self, position_ms):
        """(previous, current, next) lines to show at ``position_ms``; empty lines are breaks."""
        i = self.index_at(position_ms)
        lines = self.lines
        prev_line = next((lines[j] for j in range(i - 1, -1, -1) if lines[j]), "") if i > 0 else ""
        next_line = next((lines[j] for j in range(i + 1, len(lines)) if lines[j]), "")
        current = (lines[i] or self.BREAK) if i >= 0 else ""
        return prev_line, current, next_line

