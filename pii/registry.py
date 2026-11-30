

import threading
import time
from typing import Iterable


class TracePiiRegistry:
    """Known PII values per trace, consulted by the exporter at export time.
    Entries expire after `ttl_seconds` in case a root span is never exported."""

    def __init__(self, ttl_seconds: float = 3600):
        self._lock = threading.Lock()
        self._values: dict[int, tuple[float, set[str]]] = {}
        self._ttl = ttl_seconds

    def register(self, trace_id: int, values: Iterable[str]) -> None:
        now = time.monotonic()
        with self._lock:
            _, current = self._values.get(trace_id, (now, set()))
            current.update(v for v in values if v)
            self._values[trace_id] = (now, current)
            if len(self._values) > 1000:
                self._values = {k: v for k, v in self._values.items() if now - v[0] < self._ttl}

    def get(self, trace_id: int) -> set[str]:
        with self._lock:
            return set(self._values.get(trace_id, (0, set()))[1])

    def discard(self, trace_id: int) -> None:
        with self._lock:
            self._values.pop(trace_id, None)
