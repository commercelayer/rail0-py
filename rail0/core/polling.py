"""Reading a record again and again until it settles."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TypeVar

from .error import Rail0ApiError, WaitTimeoutError
from .http import RETRYABLE

T = TypeVar("T")

#: Seconds left to the read made at the deadline, which would have none.
_LAST_READ = 1.0


def wait_until(
    kind: str,
    id: str,
    read: Callable[[float], T],
    settled: Callable[[T], bool],
    *,
    timeout: float,
    interval: float,
) -> T:
    """Read at once, then every ``interval`` seconds, until ``settled`` or the deadline.

    ``read`` takes the seconds it may last. A read lost to the network, a 429 or a 5xx says
    nothing about the operation, so the wait goes on: anything else is raised. A Retry-After
    longer than the interval is honored, and nothing is read before it even when it ends after
    the deadline.
    """
    if not interval > 0:
        raise ValueError("interval must be more than 0 seconds")
    deadline = time.monotonic() + timeout
    last: T | None = None
    while True:
        failure: Exception | None = None
        delay = interval
        try:
            last = read(max(deadline - time.monotonic(), _LAST_READ))
            if settled(last):
                return last
        except RETRYABLE as err:
            failure = err
        except Rail0ApiError as err:
            if err.status != 429 and err.status < 500:
                raise
            failure = err
            delay = max(interval, err.retry_after or 0)
        left = deadline - time.monotonic()
        if left > 0:
            time.sleep(min(delay, left))
        if left <= 0 or (delay > left and delay > interval):
            raise WaitTimeoutError(kind, id, timeout, last) from failure
