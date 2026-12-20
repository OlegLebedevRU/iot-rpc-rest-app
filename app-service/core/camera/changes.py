"""Cross-process hints only. Every result and ACK still comes from PostgreSQL."""

import asyncio
import logging
from contextlib import suppress
from weakref import WeakValueDictionary

from redis.exceptions import RedisError

from core.redis_helper import redis_helper

_CHANNEL = "app1.camera.committed"
log = logging.getLogger(__name__)
_waiters: WeakValueDictionary[str, asyncio.Event] = WeakValueDictionary()


def subscribe(sn: str) -> asyncio.Event:
    """One generation per SN, automatically released on timeout/cancellation."""
    return _waiters.setdefault(sn, asyncio.Event())


def wake(sn: str) -> None:
    event = _waiters.pop(sn, None)
    if event is not None:
        event.set()


async def wait(event: asyncio.Event, remaining_ms: int) -> None:
    # Lost hints, rollout with old issuers and reconnects must still make progress.
    with suppress(TimeoutError):
        async with asyncio.timeout(min(0.2, max(0, remaining_ms) / 2000)):
            await event.wait()


async def notify(sn: str) -> None:
    try:
        async with asyncio.timeout(0.05):
            await redis_helper.get_client().publish(_CHANNEL, sn)
    except TimeoutError, RedisError, RuntimeError:
        log.debug("Camera wake unavailable, using database fallback")


async def listen() -> None:
    while True:
        try:
            async with redis_helper.get_client().pubsub() as subscription:
                await subscription.subscribe(_CHANNEL)
                async for message in subscription.listen():
                    if message["type"] == "message":
                        wake(message["data"])
        except RedisError, RuntimeError, OSError:
            log.warning("Camera hint subscription interrupted, retrying")
        await asyncio.sleep(2)
