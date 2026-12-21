"""Cross-process hints only. Every result and ACK still comes from PostgreSQL."""

import asyncio
import logging
from contextlib import asynccontextmanager, suppress

from redis.exceptions import RedisError

from core.redis_helper import redis_helper
from core.signals import Signals, wait

__all__ = ("JOBS", "jobs", "listen", "notify", "subscribe", "wait", "wake")

_CHANNEL = "app1.camera.committed"
JOBS = "app1.camera.jobs"
log = logging.getLogger(__name__)
_signals = Signals()
subscribe = _signals.subscribe
wake = _signals.wake


async def heartbeat(owner: str) -> None:
    """One liveness hint per issuer, never permission to publish."""
    try:
        async with asyncio.timeout(0.5):
            await redis_helper.get_client().set(
                "app1:camera:issuer:" + owner, "1", ex=12
            )
    except TimeoutError, RedisError, RuntimeError, OSError:
        log.warning("Camera issuer liveness unavailable")


async def alive(owner: str) -> bool:
    try:
        async with asyncio.timeout(0.5):
            return bool(
                await redis_helper.get_client().exists("app1:camera:issuer:" + owner)
            )
    except TimeoutError, RedisError, RuntimeError, OSError:
        return False


async def notify(sn: str, channel: str = _CHANNEL) -> None:
    try:
        async with asyncio.timeout(0.05):
            await redis_helper.get_client().publish(channel, sn)
    except TimeoutError, RedisError, RuntimeError, OSError:
        log.debug("Camera wake unavailable, using database fallback")


async def listen(channel: str = _CHANNEL, receive=wake) -> None:
    while True:
        try:
            async with redis_helper.get_client().pubsub() as subscription:
                await subscription.subscribe(channel)
                try:
                    async for message in subscription.listen():
                        if message["type"] == "message":
                            receive(message["data"])
                finally:
                    with suppress(TimeoutError, RedisError, OSError, RuntimeError):
                        async with asyncio.timeout(0.5):
                            await subscription.unsubscribe(channel)
        except RedisError, RuntimeError, OSError:
            log.warning("Camera hint subscription interrupted, retrying")
        await asyncio.sleep(2)


@asynccontextmanager
async def jobs():
    """One bounded inbox for hints only. Durable FIFO and repair stay in Postgres."""
    event = asyncio.Event()
    keys: set[str] = set()

    def receive(sn: str):
        if sn and len(sn) <= 128 and len(keys) < 256:
            keys.add(sn)
            event.set()

    async def batch(delay: float):
        if not event.is_set() and delay > 0:
            with suppress(TimeoutError):
                async with asyncio.timeout(delay):
                    await event.wait()
        event.clear()
        result = keys.copy()
        keys.clear()
        return result

    task = asyncio.create_task(listen(JOBS, receive))
    try:
        yield batch
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
