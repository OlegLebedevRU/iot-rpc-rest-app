import asyncio
from uuid import uuid4

import pytest
from core.diagnostics.schemas import DeviceOutputEnvelope, DiagnosticSessionKind
from core.diagnostics.sessions import ConsoleInbox, DiagnosticSession, OutputRouter
from core.redis_helper import redis_helper


@pytest.mark.asyncio
async def test_console_output_is_addressed_deduplicated_and_fenced():
    lease, command = uuid4(), uuid4()
    key = "l4d:lease:active:desktop:console"
    client = redis_helper.get_client()
    await client.set(key, str(lease), ex=60)
    owner = ConsoleInbox("desktop", lease)
    other = ConsoleInbox("desktop", uuid4())
    publisher = OutputRouter()
    task = await owner.listen()
    try:
        session = DiagnosticSession("desktop", command, DiagnosticSessionKind.EXEC, 60)
        await owner.register(session)
        with pytest.raises(ValueError, match="conflict"):
            await other.register(session)
        assert (await session.queue.get()).status == "started"
        out = DeviceOutputEnvelope(session_id=command, seq=1, data="ok")
        assert not await publisher.route_output("other", out)
        assert await publisher.route_output("desktop", out)
        assert await publisher.route_output("desktop", out)
        assert (await asyncio.wait_for(session.queue.get(), 1)).data == "ok"
        await owner.mark_closing("desktop", command)
        end = DeviceOutputEnvelope(session_id=command, seq=2, eof=True)
        assert await publisher.route_output("desktop", end)
        assert (await asyncio.wait_for(session.queue.get(), 1)).eof
        assert session.queue.empty()
        await client.set(key, other.lease_id, ex=60)
        assert not await publisher.route_output("desktop", out)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_slow_consumer_cannot_grow_output_queue():
    owner = ConsoleInbox("slow", uuid4())
    session = DiagnosticSession("slow", uuid4(), DiagnosticSessionKind.EXEC, 60)
    await owner.register(session)
    for seq in range(160):
        owner.receive(
            DeviceOutputEnvelope(
                session_id=session.session_id, seq=seq, data="ok"
            ).model_dump_json()
        )
    assert session.queue.qsize() == 128
    assert not await owner.list_active()
    assert any(
        getattr(session.queue.get_nowait(), "error", None) == "output_overflow"
        for _ in range(128)
    )
