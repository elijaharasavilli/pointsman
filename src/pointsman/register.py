"""The register: one line per call in SQLite. Prompts and answers are never written down."""

from __future__ import annotations

import json
import logging
import queue
import sqlite3
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Any

log = logging.getLogger("pointsman")
KEEP_DAYS = 30
_TABLE = """CREATE TABLE IF NOT EXISTS calls (
 id TEXT PRIMARY KEY, at REAL, team TEXT, route TEXT, target TEXT, status INTEGER, stream INTEGER, tokens_in INTEGER,
 tokens_out INTEGER, cost REAL, seconds REAL, attempts TEXT);
CREATE INDEX IF NOT EXISTS calls_at ON calls(at);"""


@dataclass
class Call:
    id: str
    team: str
    route: str
    stream: bool = False
    target: str = ""
    status: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cost: float = 0.0
    seconds: float = 0.0
    attempts: list[dict[str, Any]] = field(default_factory=list)
    at: float = field(default_factory=time.time)

    @property
    def saved(self) -> bool:
        """The first track failed, and the app never knew."""
        return self.status == 200 and len(self.attempts) > 1

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "saved": self.saved}


class Register:
    """Writes in its own thread, so a slow disk never slows a call down."""

    def __init__(self, path: str, keep: int = 200):
        self.path = path
        self.lost = 0  # calls that could not be written
        self.recent: deque[Call] = deque(maxlen=keep)
        self._queue: queue.Queue[Call | threading.Event | None] = queue.Queue()
        with sqlite3.connect(path) as db:
            db.executescript(_TABLE)
        self._thread = threading.Thread(target=self._write, name="pointsman-register", daemon=True)
        self._thread.start()

    def add(self, call: Call) -> None:
        self.recent.appendleft(call)
        self._queue.put(call)

    def _write(self) -> None:
        """Everything that is waiting goes into one transaction, so many calls at once cost one disk write."""
        db = sqlite3.connect(self.path)
        db.execute("DELETE FROM calls WHERE at < ?", (time.time() - KEEP_DAYS * 86400,))
        db.commit()
        running = True
        while running:
            items = [self._queue.get()]
            while not self._queue.empty():
                items.append(self._queue.get_nowait())
            running = None not in items
            rows = [(c.id, c.at, c.team, c.route, c.target, c.status, c.stream, c.tokens_in, c.tokens_out, c.cost, c.seconds,
                     json.dumps(c.attempts)) for c in items if isinstance(c, Call)]
            try:
                with db:
                    db.executemany("INSERT OR REPLACE INTO calls VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            except sqlite3.Error as e:  # a full disk must not stop the gateway, or this thread
                self.lost += len(rows)
                log.warning("the register could not write %d call(s): %s", len(rows), e)
            for done in items:
                if isinstance(done, threading.Event):
                    done.set()
        db.close()

    def flush(self) -> None:
        done = threading.Event()
        self._queue.put(done)
        done.wait(5)

    def close(self) -> None:
        self._queue.put(None)
        self._thread.join(5)

    def totals(self, since: float) -> dict[str, Any]:
        """The numbers of the last day, for the board and `pointsman stats`."""
        db = sqlite3.connect(self.path)
        try:
            calls, answered, saved, refused, cost, tokens = db.execute(
                "SELECT COUNT(*), TOTAL(status = 200), TOTAL(status = 200 AND json_array_length(attempts) > 1), TOTAL(status = 429), "
                "TOTAL(cost), TOTAL(tokens_in + tokens_out) FROM calls WHERE at >= ?", (since,)).fetchone()
            middle = db.execute("SELECT seconds FROM calls WHERE at >= ? AND status = 200 ORDER BY seconds LIMIT 1 OFFSET ?",
                                (since, int(answered) // 2)).fetchone()
        finally:
            db.close()
        return {"calls": calls, "answered": int(answered), "saved": int(saved), "refused": int(refused), "cost": round(cost, 6),
                "tokens": int(tokens), "median_seconds": middle[0] if middle else 0.0}
