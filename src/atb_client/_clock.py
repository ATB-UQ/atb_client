"""Time, behind one seam so tests can run a fake clock.

The sync driver sleeps with :func:`time.sleep` (looked up at call time, so patching
``time.sleep`` works); the async driver awaits :func:`async_sleep`. Deadlines are
measured with :func:`monotonic`.
"""

from __future__ import annotations

import asyncio
import time
from typing import Optional


def monotonic() -> float:
    """Return a monotonic clock reading, in seconds."""
    return time.monotonic()


def sleep(seconds: float) -> None:
    """Block the calling thread for `seconds`."""
    time.sleep(seconds)


async def async_sleep(seconds: float) -> None:
    """Suspend the calling coroutine for `seconds`."""
    await asyncio.sleep(seconds)


class Deadline:
    """``timeout`` seconds from now; ``None`` means no deadline."""

    def __init__(self, timeout: Optional[float]) -> None:
        """Start the deadline; `timeout=None` means it never expires."""
        self.timeout = timeout
        self.at = None if timeout is None else monotonic() + timeout

    def remaining(self) -> Optional[float]:
        """Seconds left, or `None` with no deadline."""
        if self.at is None:
            return None
        return self.at - monotonic()

    def expired(self) -> bool:
        """True once `remaining()` has reached zero."""
        remaining = self.remaining()
        return remaining is not None and remaining <= 0

    def clamp(self, delay: float) -> float:
        """Shorten `delay` so it does not overrun the deadline."""
        remaining = self.remaining()
        return delay if remaining is None else max(0.0, min(delay, remaining))
