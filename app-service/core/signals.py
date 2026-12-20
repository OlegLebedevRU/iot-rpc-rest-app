"""Coalesce local signals by key without retaining idle devices or caller state."""

import asyncio
import logging
from contextlib import suppress
from weakref import WeakValueDictionary

from redis.exceptions import RedisError


class Signals:
    def __init__(self) -> None:
        self.waiters: WeakValueDictionary[str, asyncio.Event] = WeakValueDictionary()

    def subscribe(self, key: str) -> asyncio.Event:
        return self.waiters.setdefault(key, asyncio.Event())

    def wake(self, key: str) -> None:
        event = self.waiters.pop(key, None)
        if event is not None:
            event.set()


async def wait(event: asyncio.Event, remaining_ms: int) -> None:
    """Bound lost-hint recovery and leave time for the final authoritative read."""
    with suppress(TimeoutError):
        async with asyncio.timeout(min(0.2, max(0, remaining_ms) / 2000)):
            await event.wait()


async def relay(client, channel: str, receive) -> asyncio.Task:
    """Finish subscribing before exposing a queue. Reconnect while listeners exist."""
    log = logging.getLogger(__name__)

    async def open_channel():
        pubsub = client.pubsub()
        try:
            await pubsub.subscribe(channel)
            # subscribe() writes to the socket. Wait for Redis to confirm the
            # subscription before exposing the route to a fast publisher.
            async with asyncio.timeout(5):
                confirmation = await pubsub.get_message(timeout=None)
                if not confirmation or confirmation["type"] != "subscribe":
                    raise RuntimeError("Missing Redis subscription confirmation")
            return pubsub
        except BaseException:
            await pubsub.aclose()
            raise

    async def run(subscription):
        while True:
            try:
                if subscription is None:
                    subscription = await open_channel()
                async with subscription:
                    async for msg in subscription.listen():
                        if msg["type"] == "message":
                            try:
                                receive(msg["data"])
                            except ValueError, KeyError, AttributeError, TypeError:
                                log.warning("Invalid event on %s", channel)
            except RedisError, OSError, RuntimeError:
                log.warning("Subscription interrupted on %s", channel)
            subscription = None
            await asyncio.sleep(1)

    subscription = await open_channel()
    task = asyncio.create_task(run(subscription))
    try:
        # Enter the pubsub context even when a caller unsubscribes immediately.
        await asyncio.sleep(0)
        return task
    except BaseException:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        raise
