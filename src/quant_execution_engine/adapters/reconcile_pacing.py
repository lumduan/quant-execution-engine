"""Pacing and log-throttling shared by the broker reconcilers.

Both exist because a reconciler repeats itself every few seconds for as long as a condition
lasts. On AWS one stranded row logged the same warning about 13,400 times in 48 h (GH #378,
measured 2026-12-05), and a broker with no session was polled every 12 s for days (GH #490).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Hashable

from src.quant_execution_engine.adapters.session import BreakerState, SessionCircuitBreaker

REPEAT_LOG_SECONDS = 3600.0
BLIND_POLL_SECONDS = 300.0


class RepeatLog:
    """Log a recurring warning on its first occurrence, then at most once per interval.

    The repeat states how many occurrences it stands for, so throttling never reads as the
    condition having gone away. One instance per reconciler, which lives as long as the process.
    """

    def __init__(
        self,
        *,
        every_seconds: float = REPEAT_LOG_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._every = every_seconds
        self._clock = clock
        self._seen: dict[Hashable, tuple[float, int]] = {}  # key -> (last logged, held back)

    def warning(self, logger: logging.Logger, key: Hashable, msg: str, *args: object) -> None:
        """Emit ``msg`` unless ``key`` was already logged within the interval."""
        now = self._clock()
        last = self._seen.get(key)
        if last is not None and now - last[0] < self._every:
            self._seen[key] = (last[0], last[1] + 1)
            return
        held = last[1] if last is not None else 0
        # Drop keys that have been quiet for two intervals, so resolved orders do not pile up.
        self._seen = {k: v for k, v in self._seen.items() if now - v[0] < 2 * self._every}
        self._seen[key] = (now, 0)
        if held:
            logger.warning(msg + " [+%d repeats since the last line]", *args, held)
        else:
            logger.warning(msg, *args)

    def clear(self, key: Hashable) -> None:
        """The condition ended: the next occurrence is news and logs at once."""
        self._seen.pop(key, None)


class ReconcilePacer:
    """Slow the loop down only while it is certain to learn nothing.

    🔴 It takes BOTH conditions: the breaker is OPEN **and** the last pass could not read the
    venue at all. The breaker follows the session heartbeat, not the order list, so slowing on
    the breaker alone could sit on a real fill for minutes while the order list still answers.
    The fail direction is therefore to keep polling: any successful read, or a closed breaker,
    restores the normal interval on the very next tick.
    """

    def __init__(
        self,
        breaker: SessionCircuitBreaker,
        *,
        blind_interval_seconds: float = BLIND_POLL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._breaker = breaker
        self._blind_interval = blind_interval_seconds
        self._clock = clock
        self._blind_since_pass: float | None = None

    def due(self) -> bool:
        """Should this tick run a pass?"""
        if self._blind_since_pass is None or self._breaker.state is not BreakerState.OPEN:
            return True
        return self._clock() - self._blind_since_pass >= self._blind_interval

    def record(self, *, read: int, unreadable: int) -> None:
        """Report a finished pass: how many venue reads worked, and how many did not."""
        self._blind_since_pass = self._clock() if unreadable and not read else None
