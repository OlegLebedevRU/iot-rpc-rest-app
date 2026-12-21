"""Cross-process hints only. Every result and ACK still comes from PostgreSQL."""

import asyncio
import logging

from redis.exceptions import RedisError

from core.redis_helper import redis_helper
from core.signals import Signals, wait

__all__ = ("listen", "notify", "subscribe", "wait", "wake")

_CHANNEL = "app1.camera.committed"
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
    except TimeoutError, RedisError, RuntimeError:
        log.warning("Camera issuer liveness unavailable")


async def alive(owner: str) -> bool:
    try:
        async with asyncio.timeout(0.5):
            return bool(
                await redis_helper.get_client().exists("app1:camera:issuer:" + owner)
            )
    except TimeoutError, RedisError, RuntimeError:
        return False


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
