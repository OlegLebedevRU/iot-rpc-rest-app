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
    assert session.queue.qsize() == 1
    assert not await owner.list_active()
    assert session.queue.get_nowait().error == "output_overflow"


@pytest.mark.asyncio
async def test_rpc_requires_live_route_but_cancel_and_final_output_still_work():
    from core.schemas.device_tasks import TaskResponsePayload
    from core.services.device_tasks import _console_allowed

    lease, command = uuid4(), uuid4()
    owner = ConsoleInbox("pc", lease)
    session = DiagnosticSession("pc", command, DiagnosticSessionKind.EXEC, 30)
    client = redis_helper.get_client()
    await client.set("l4d:lease:active:pc:console", str(lease), ex=60)
    data = {
        "id": uuid4(),
        "created_at": 1,
        "status": 0,
        "header": {
            "device_id": 1,
            "method_code": 7001,
            "ext_task_id": "diag:00000000:7001",
        },
        "payload": {"dt": [{"session_id": str(command)}]},
    }
    task = TaskResponsePayload.model_validate(data)
    assert not await _console_allowed("pc", task)
    await owner.register(session)
    assert await _console_allowed("pc", task)
    assert not await _console_allowed("another", task)
    await owner.mark_closing("pc", command)
    assert not await _console_allowed("pc", task)
    task.header.method_code = 7002
    assert await _console_allowed("pc", task)
    await owner.remove("pc", command)
    with pytest.raises(ValueError, match="conflict"):
        await owner.register(session)
    assert 0 < await client.ttl(f"l4d:diag:pc:{command}") <= 35


@pytest.mark.asyncio
async def test_failed_publication_retires_route_without_waiting_for_timeout():
    from unittest.mock import AsyncMock

    from core.diagnostics.schemas import ExecDiagnosticMessage
    from core.diagnostics.service import DiagnosticService
    from core.diagnostics.sessions import can_dispatch

    lease, command = uuid4(), uuid4()
    await redis_helper.get_client().set(
        "l4d:lease:active:pc:console", str(lease), ex=60
    )
    owner = ConsoleInbox("pc", lease)
    sender = AsyncMock()
    sender.send.side_effect = TimeoutError()
    service = DiagnosticService(owner, sender)
    with pytest.raises(TimeoutError):
        await service.exec(
            "pc", ExecDiagnosticMessage(session_id=command, command_line="echo test")
        )
    assert not await owner.list_active()
    assert not await can_dispatch("pc", str(command))


@pytest.mark.asyncio
async def test_expired_command_cancelled_once_and_foreign_stop_cannot_cancel_exec():
    from datetime import UTC, datetime, timedelta
    from unittest.mock import AsyncMock

    from api.internal_v1.diagnostics import _forward_session_queue
    from core.diagnostics.schemas import StopLogMessage
    from core.diagnostics.service import DiagnosticService

    owner = ConsoleInbox("pc", uuid4())
    session = DiagnosticSession(
        "pc",
        uuid4(),
        DiagnosticSessionKind.EXEC,
        1,
        created_at=datetime.now(UTC) - timedelta(seconds=5),
    )
    await owner.register(session)
    sender = AsyncMock()
    service = DiagnosticService(owner, sender)
    assert not await service.stop_log(
        "pc", StopLogMessage(session_id=session.session_id)
    )
    await _forward_session_queue(AsyncMock(), session, service=service)
    sender.send.assert_awaited_once()
    assert sender.send.await_args.args[1].method_code == 7002
    assert not await service.close_session("pc", session.session_id)


@pytest.mark.asyncio
async def test_console_issue_commits_one_checked_statement_before_notification(
    monkeypatch,
):
    from unittest.mock import AsyncMock, MagicMock

    from core.schemas.device_tasks import TaskCreate
    from core.services.device_tasks import DeviceTasksService
    from sqlalchemy.dialects.postgresql import asyncpg
    from sqlalchemy.ext.asyncio import AsyncSession

    db = MagicMock(spec=AsyncSession)
    db.execute.return_value = MagicMock()
    db.execute.return_value.one_or_none.return_value = (uuid4(), 1234)
    task = TaskCreate(
        device_id=7,
        method_code=7001,
        priority=0,
        ext_task_id="diag:00000000:7001",
        ttl=1,
        payload={"dt": [{"session_id": str(uuid4()), "command_line": "echo test"}]},
    )
    sent = AsyncMock()

    async def publish(*args, **kwargs):
        db.begin.return_value.__aexit__.assert_awaited_once()
        await sent(*args, **kwargs)

    monkeypatch.setattr("core.services.device_tasks.send_tsk", publish)
    service = DeviceTasksService(db, 3)
    await service.create_console("pc", task, 20)
    db.execute.assert_awaited_once()
    # Python-side column defaults can bind NULL inside a data-modifying CTE.
    compiled = db.execute.await_args.args[0].compile(dialect=asyncpg.dialect())
    assert "created_at, is_deleted)" in str(compiled)
    assert "false AS" in str(compiled)
    assert all(value is not None for value in compiled.params.values())
    sent.assert_awaited_once()
    assert 0 < sent.await_args.kwargs["expiration"] <= 20
    db.execute.return_value.one_or_none.return_value = None
    with pytest.raises(ValueError, match="unavailable"):
        await service.create_console("pc", task, 20)
    sent.assert_awaited_once()


@pytest.mark.asyncio
async def test_forwarder_sends_json_text_and_retires_route_on_eof():
    import json
    from unittest.mock import AsyncMock

    from api.internal_v1.diagnostics import _forward_session_queue
    from core.diagnostics.service import DiagnosticService
    from core.diagnostics.sessions import can_dispatch

    lease = uuid4()
    await redis_helper.get_client().set(
        "l4d:lease:active:pc:console", str(lease), ex=60
    )
    owner = ConsoleInbox("pc", lease)
    session = DiagnosticSession("pc", uuid4(), DiagnosticSessionKind.EXEC, 15)
    await owner.register(session)
    socket = AsyncMock()
    sender = AsyncMock()
    end = DeviceOutputEnvelope(
        session_id=session.session_id, seq=1, data="тест", eof=True, exit_code=0
    )
    owner.receive(end.model_dump_json())
    await _forward_session_queue(
        socket, session, service=DiagnosticService(owner, sender)
    )
    data = [json.loads(call.args[0]) for call in socket.send_text.await_args_list]
    assert [item["type"] for item in data] == ["status", "output"]
    assert data[1]["eof"] and data[1]["data"] == "тест"
    assert not await can_dispatch("pc", str(session.session_id))
    sender.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_out_reorders_eof_without_delaying_contiguous_frames():
    session = DiagnosticSession("pc", uuid4(), DiagnosticSessionKind.EXEC, 10)
    for seq in [1, 3, 3, 2, 2]:
        assert session.accept(
            DeviceOutputEnvelope(session_id=session.session_id, seq=seq, eof=seq == 3)
        )
        if seq == 3:
            assert session.queue.qsize() == 1
    assert session.gap_timer is None
    assert [session.queue.get_nowait().seq for _ in range(3)] == [1, 2, 3]
    assert session.queue.empty()


@pytest.mark.asyncio
async def test_permanent_gap_has_bounded_wait_and_late_data_is_discarded():
    session = DiagnosticSession("pc", uuid4(), DiagnosticSessionKind.EXEC, 10)
    for seq in [0, 3, 2]:
        assert session.accept(
            DeviceOutputEnvelope(session_id=session.session_id, seq=seq, eof=seq == 3)
        )
    assert session.queue.get_nowait().seq == 0
    assert (await asyncio.wait_for(session.queue.get(), 1)).seq == 2
    assert session.queue.get_nowait().eof
    assert session.accept(DeviceOutputEnvelope(session_id=session.session_id, seq=1))
    assert session.queue.empty() and session.gap_timer is None


@pytest.mark.asyncio
async def test_pending_and_ready_output_share_one_budget():
    session = DiagnosticSession(
        "pc", uuid4(), DiagnosticSessionKind.EXEC, 10, queue=asyncio.Queue(2)
    )
    for seq in [1, 3]:
        assert session.accept(
            DeviceOutputEnvelope(session_id=session.session_id, seq=seq)
        )
    assert not session.accept(
        DeviceOutputEnvelope(session_id=session.session_id, seq=4)
    )
    assert not session.pending and session.gap_timer is None
    assert session.queue.get_nowait().error == "output_overflow"
