"""Loss-tolerant worker hints. The database remains authoritative after reconnect."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from math import ceil

from faststream.rabbit import QueueType, RabbitQueue
from sqlalchemy.ext.asyncio import AsyncSession

from core.fs_broker import fs_router
from core.models import db_helper

log = logging.getLogger(__name__)
CAMERA = "app1.internal.camera.wake"
INVENTORY = "app1.internal.inventory.wake"


RPC = "app1.internal.rpc.wake"


def wake_queue(name: str) -> RabbitQueue:
    if name == RPC:
        return RabbitQueue(
            name, QueueType.QUORUM, durable=True, arguments={"x-max-length": 4096}
        )
    return RabbitQueue(
        name, durable=False, arguments={"x-max-length": 256, "x-message-ttl": 10000}
    )


async def notify(queue: str, key: str = "", *, due: datetime | None = None) -> None:
    try:
        async with asyncio.timeout(0.4):
            await fs_router.broker.publish(
                key.encode(),
                routing_key=queue,
                mandatory=False,
                persist=due is not None,
                headers=(
                    {"x-opt-delivery-time": ceil(due.timestamp() * 1000)}
                    if due
                    else None
                ),
            )
    except Exception:
        log.debug(
            "Wake unavailable for %s; reconciliation will recover", queue, exc_info=True
        )


@asynccontextmanager
async def listen(name: str):
    event = asyncio.Event()
    keys: set[str] = set()

    async def receive(message):
        if len(message.body) <= 128 and len(keys) < 256:
            keys.add(message.body.decode("utf-8", errors="replace"))
        event.set()

    async def consume():
        while True:
            try:
                queue = await fs_router.broker.declare_queue(wake_queue(name))
                tag = await queue.consume(receive, no_ack=True)
                event.set()
                try:
                    await asyncio.Future()
                finally:
                    with suppress(Exception):
                        await queue.cancel(tag)
            except Exception:
                log.warning("Wake listener unavailable for %s", name, exc_info=True)
                await asyncio.sleep(5)

    async def wait(delay: float):
        if not event.is_set() and delay > 0:
            with suppress(TimeoutError):
                await asyncio.wait_for(event.wait(), delay)
        event.clear()
        batch = keys.copy()
        keys.clear()
        return batch

    task = asyncio.create_task(consume())
    try:
        yield wait
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


async def drain(
    queue: str, deliver: Callable[[AsyncSession], Awaitable[bool | datetime]]
) -> int:
    """Commit a delivery before scheduling its retry. Never trust a hint as work."""
    for _ in range(20):
        async with db_helper.session_factory() as session, session.begin():
            result = await deliver(session)
        if not result:
            return 15
        if isinstance(result, datetime):
            await notify(queue, due=result)
    return 0
