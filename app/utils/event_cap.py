"""A bounded in-memory cap on how many events one key may send per window."""

import time
from collections import OrderedDict
from collections.abc import Callable


class EventCap:
    """Fixed-window counter per key; the least recently used key is dropped once keys_max is reached."""

    def __init__(
        self,
        limit: int,
        window_s: float,
        keys_max: int,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if limit < 1 or window_s <= 0 or keys_max < 1:
            raise ValueError("limit, window_s and keys_max must be positive")
        self._limit = limit
        self._window_s = window_s
        self._keys_max = keys_max
        self._clock = clock
        self._windows: OrderedDict[str, tuple[float, int]] = OrderedDict()

    def allow(self, key: str, count: int) -> bool:
        """Count `count` events for `key` and return True, or return False and count nothing if over the limit."""
        if count < 1:
            raise ValueError("count must be at least 1")
        now_s = self._clock()
        started_s, used = self._windows.get(key, (now_s, 0))
        if now_s - started_s >= self._window_s:
            started_s, used = now_s, 0
        if used + count > self._limit:
            self._remember(key, started_s, used)
            return False
        self._remember(key, started_s, used + count)
        return True

    def _remember(self, key: str, started_s: float, used: int) -> None:
        self._windows[key] = (started_s, used)
        self._windows.move_to_end(key)
        while len(self._windows) > self._keys_max:
            self._windows.popitem(last=False)

    def __len__(self) -> int:
        return len(self._windows)
