"""Cross-process CTL dispatch, including agents without a lease field."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from core.redis_helper import redis_helper
from core.remote_input.pending import PendingCommandRegistry
from core.remote_input.schemas import CtlAck, CtlNack

pytestmark = pytest.mark.anyio
SN = "test-desk"
ACTIVE = f"l4d:lease:active:{SN}"


@asynccontextmanager
async def listening():
    owner = PendingCommandRegistry()
    task = await owner.listen()
    try:
        yield owner
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.fixture
def router():
    consumer = PendingCommandRegistry()
    consumer.forward = True
    return consumer


async def test_addressed_ack_and_nack(router):
    client = redis_helper.get_client()
    a, b, lease = uuid4(), uuid4(), uuid4()
    await client.set(ACTIVE, str(lease))
    async with listening() as one, listening() as two:
        assert one.channel != two.channel
        f = await one.register(a, lease, SN, "inventory_get")
        g = await two.register(b, lease, SN, "stream_start")
        with pytest.raises(RuntimeError, match="Duplicate"):
            await two.register(a, lease, SN, "inventory_get")
        assert a not in two._pending
        assert two._by_lease == {lease: {b}}
        ack = CtlAck(command_id=a, sn=SN, result="inventory", terminal_time_ms=12)
        assert not await router.reply(ack.model_copy(update={"sn": "other"}))
        assert not await router.reply(ack.model_copy(update={"lease_id": uuid4()}))
        assert not await router.reply(ack.model_copy(update={"command_id": uuid4()}))
        assert not f.done()
        assert await router.reply(ack)
        result = await asyncio.wait_for(f, 1)
        assert result.terminal_time_ms == 12
        assert not g.done()
        assert await router.reply(
            CtlNack(
                command_id=b, sn=SN, lease_id=lease, code="unsupported", message="no"
            )
        )
        assert (await asyncio.wait_for(g, 1)).code == "unsupported"
        assert not one._pending and not two._pending
        assert not one._deliver(ack)
        assert 0 < await client.pttl(f"app1:ctl:{a}") <= 5000


async def test_revoke_replacement_and_legacy_lease_check(router):
    client = redis_helper.get_client()
    command, lease = uuid4(), uuid4()
    ack = CtlAck(command_id=command, sn=SN)
    async with listening() as first:
        f = await first.register(command, lease, SN, "stream_stop")
        assert not await router.reply(ack)
        await client.set(ACTIVE, str(uuid4()))
        assert not await router.reply(ack)
        assert await first.cancel_for_lease(lease) == 1
        assert (await f).result == "unconfirmed"
        assert not first._deliver(ack)
    async with listening() as second:
        assert second.channel != first.channel
        # Redis PUBLISH counts transport subscribers, not accepted ACKs.
        # A late frame addressed to the retired channel cannot finish the new command.
        await client.set(ACTIVE, str(lease))
        new = uuid4()
        waiting = await second.register(new, lease, SN, "stream_stop")
        await router.reply(ack)
        assert await router.reply(
            ack.model_copy(update={"command_id": new, "terminal_time_ms": 9})
        )
        assert (await asyncio.wait_for(waiting, 1)).terminal_time_ms == 9
        assert not second._pending


async def test_timeout_cancel_and_duplicate_do_not_retain_waiters():
    owner = PendingCommandRegistry()
    command, lease = uuid4(), uuid4()
    f = await owner.register(command, lease, SN, "lease_renew", timeout_sec=0.01)
    with pytest.raises(RuntimeError, match="Duplicate"):
        await owner.register(command, lease, SN, "lease_renew")
    with pytest.raises(TimeoutError):
        await f
    assert not await owner.reply(CtlAck(command_id=command, sn=SN))
    g = await owner.register(uuid4(), lease, SN, "stream_start")
    g.cancel()
    await asyncio.sleep(0)
    assert not owner._pending
    assert not owner._by_lease


async def test_owner_rechecks_sn_and_lease_when_route_is_local():
    owner = PendingCommandRegistry()
    command, lease = uuid4(), uuid4()
    f = await owner.register(command, lease, SN, "lease_renew")
    assert not await owner.reply(CtlAck(command_id=command, sn="other", lease_id=lease))
    assert not await owner.reply(CtlAck(command_id=command, sn=SN, lease_id=uuid4()))
    assert not f.done()
    assert await owner.reply(CtlAck(command_id=command, sn=SN, lease_id=lease))
    assert not await owner.reply(CtlAck(command_id=command, sn=SN, lease_id=lease))
    assert f.done()


async def test_limit_and_revocation_only_touch_one_lease(monkeypatch):
    from core.config import settings

    monkeypatch.setattr(settings.remote_input, "pending_max_per_lease", 1)
    owner = PendingCommandRegistry()
    a, b = uuid4(), uuid4()
    f = await owner.register(uuid4(), a, SN, "key_event")
    other = await owner.register(uuid4(), b, SN, "mouse_click")
    with pytest.raises(RuntimeError, match="per lease"):
        await owner.register(uuid4(), a, SN, "key_event")
    assert await owner.cancel_for_lease(a) == 1
    assert (await f).result == "unconfirmed"
    assert not other.done()
    again = await owner.register(uuid4(), a, SN, "mouse_click")
    await asyncio.sleep(0)
    assert set(owner._by_lease) == {a, b}
    other.cancel()
    again.cancel()
    await asyncio.sleep(0)
    assert not owner._by_lease and not owner._pending
