"""A tiny in-process event bus: the runner publishes, the live dashboard subscribes.

Every event is kept in ``history`` so a browser that connects late (or a replay
of a finished run) sees the whole run from the start.
"""
from __future__ import annotations

import json
import queue
import threading
import time


class Bus:
    def __init__(self) -> None:
        self.t0 = time.monotonic()
        self.history: list[dict] = []
        self._subs: list[queue.Queue] = []
        self._lock = threading.Lock()

    def now(self) -> float:
        return round(time.monotonic() - self.t0, 3)

    def publish(self, type_: str, **data) -> dict:
        ev = {"type": type_, "t": self.now(), **data}
        with self._lock:
            self.history.append(ev)
            subs = list(self._subs)
        for q in subs:
            q.put(ev)
        return ev

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue()
        with self._lock:
            for ev in self.history:
                q.put(ev)
            self._subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    def dump(self, path) -> None:
        with open(path, "w", encoding="utf-8") as f:
            for ev in self.history:
                f.write(json.dumps(ev) + "\n")


class NullBus(Bus):
    """Bus that records nothing (used by tests and library calls)."""

    def publish(self, type_: str, **data) -> dict:  # noqa: D401
        return {"type": type_, **data}
