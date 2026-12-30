"""One way to wait for a port or a model: never longer than the time that is left."""
from __future__ import annotations

import asyncio
import math
from typing import Awaitable, Callable, TypeVar

T = TypeVar("T")


class CallCancelled(Exception):
    """The call was cancelled from inside: a client library whose own task was stopped, for example."""


async def within(make: Callable[[], Awaitable[T]], timeout_s: float) -> T:
    """Await `make()` for at most `timeout_s` seconds. With no time left the call is never started, so nothing
    is left half-done. Raises TimeoutError. A call that cancels itself is a failed call like any other; only
    when this request itself is being cancelled does that go on to whoever waits for it."""
    if timeout_s <= 0:
        raise TimeoutError
    try:
        return await asyncio.wait_for(make(), None if math.isinf(timeout_s) else timeout_s)
    except asyncio.CancelledError:
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise
        raise CallCancelled("the call was cancelled from inside") from None
