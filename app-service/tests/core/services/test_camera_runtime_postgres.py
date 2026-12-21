"""Opt-in lock/rollback checks in a disposable schema of camera_runtime_test."""

import asyncio
import copy
import os
from typing import cast
from uuid import uuid4

import pytest
from core.camera.authority_state import load_state
from core.camera.runtime_state import initial_state
from core.camera.runtime_store import AuthorityStore, combine
from core.models.camera_authority import CameraAuthority, CameraHistory
from core.models.devices import Device
from sqlalchemy import Table, func, insert, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema

URL = os.environ.get("CAMERA_RUNTIME_TEST_DB_URL", "")
pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(
        not URL, reason="isolated camera_runtime_test PostgreSQL not configured"
    ),
]


async def test_postgres_fence_serialization_rollback_and_missing_state():
    assert URL.endswith("/camera_runtime_test"), "Never run on a production database"
    schema = "camera_runtime_" + uuid4().hex
    engine = create_async_engine(
        URL, execution_options={"schema_translate_map": {None: schema}}
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    store = AuthorityStore(sessions)
    original_boot, retired_boot = str(uuid4()), str(uuid4())
    legacy = {
        **initial_state(),
        "version": 1,
        "counter": 100,
        "boot": original_boot,
        "retired": [retired_boot],
    }
    try:
        async with engine.begin() as connection:
            await connection.execute(CreateSchema(schema))
            await connection.run_sync(cast(Table, Device.__table__).create)
            await connection.run_sync(cast(Table, CameraAuthority.__table__).create)
            await connection.run_sync(cast(Table, CameraHistory.__table__).create)
            await connection.execute(insert(Device).values(device_id=1, sn="fixture"))
            await connection.execute(
                insert(CameraAuthority).values(sn="fixture", state=legacy)
            )

        async def sample():
            async with store.locked("fixture") as (_, now):
                return now

        async with sessions() as locker, locker.begin():
            await locker.execute(select(CameraAuthority).with_for_update())
            pending = asyncio.create_task(sample())
            await asyncio.sleep(0.1)
            assert not pending.done()
            lower_bound = await locker.scalar(select(func.clock_timestamp()))
        assert lower_bound is not None and await pending >= lower_bound

        async def advance():
            async with store.locked("fixture") as (row, _):
                counter = row.state["counter"]
                await asyncio.sleep(0.005)
                row.state["counter"] = counter + 1

        await asyncio.gather(*(advance() for _ in range(8)))
        upgraded = await store.get("fixture")
        assert upgraded["counter"] == 108 and upgraded["version"] == 2
        assert upgraded["boot"] == original_boot and upgraded["retired"] == [
            retired_boot
        ]
        original = await store.get("fixture")
        with pytest.raises(RuntimeError):
            async with store.locked("fixture") as (row, _):
                row.state["counter"] = 0
                raise RuntimeError("transaction interrupted")
        assert await store.get("fixture") == original
        with pytest.raises(ValueError, match="authority_corrupt"):
            async with store.locked("fixture") as (row, _):
                del row.state["counter"]
        assert await store.get("fixture") == original
        async with store.locked("fixture") as (row, _):
            row.state["retired"].append(str(uuid4()))
            copy_before_restart = copy.deepcopy(row.state)
        restarted = AuthorityStore(sessions)
        assert await restarted.get("fixture") == copy_before_restart
        with pytest.raises(ValueError, match="not_provisioned"):
            async with restarted.locked("missing"):
                pass
    finally:
        async with engine.begin() as connection:
            await connection.execute(DropSchema(schema, cascade=True, if_exists=True))
        await engine.dispose()


async def test_real_migration_seeds_and_only_new_device_insert_creates_authority(
    monkeypatch,
):
    import importlib.util
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import func, select, text

    assert URL.endswith("/camera_runtime_test")
    schema = "camera_migration_" + uuid4().hex
    engine = create_async_engine(URL)
    path = next(
        (Path(__file__).resolve().parents[3] / "alembic/versions").glob(
            "*0013_camera_authority*"
        )
    )
    spec = importlib.util.spec_from_file_location("camera_migration", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    try:
        async with engine.begin() as connection:
            await connection.execute(CreateSchema(schema))
            await connection.execute(
                text('SET LOCAL search_path = "' + schema + '", public')
            )
            await connection.run_sync(cast(Table, Device.__table__).create)
            await connection.execute(insert(Device).values(device_id=1, sn="original"))

            def upgrade(conn):
                monkeypatch.setattr(
                    module, "op", Operations(MigrationContext.configure(conn))
                )
                module.upgrade()

            await connection.run_sync(upgrade)
            authority_module = module
            for revision in ("0015_camera_history", "0016_camera_context"):
                migration = next(path.parent.glob(f"*{revision}.py"))
                item = importlib.util.spec_from_file_location(revision, migration)
                assert item and item.loader
                module = importlib.util.module_from_spec(item)
                item.loader.exec_module(module)
                await connection.run_sync(upgrade)
            assert (
                await connection.scalar(select(CameraAuthority.issuer_context)) is None
            )
            assert (
                await connection.scalar(text("select count(*) from tb_camera_history"))
                == 0
            )

            state = (
                await connection.execute(
                    select(CameraAuthority.state).where(
                        CameraAuthority.sn == "original"
                    )
                )
            ).scalar_one()
            assert state["version"] == 1  # Immutable migration stays unchanged.
            assert load_state(state) == initial_state()
            await connection.execute(
                insert(Device).values(device_id=2, sn="new-device")
            )
            assert (
                await connection.execute(
                    select(func.count()).select_from(CameraAuthority)
                )
            ).scalar_one() == 2
            # A missing fence is not recreated by ordinary device UPDATE/upsert.
            await connection.execute(
                text("DELETE FROM tb_camera_authorities WHERE sn='original'")
            )
            await connection.execute(
                text("UPDATE tb_devices SET device_id=1 WHERE sn='original'")
            )
            assert (
                await connection.execute(
                    select(func.count()).select_from(CameraAuthority)
                )
            ).scalar_one() == 1
            # Device CRUD/renaming remains compatible, while old SN fences survive.
            await connection.execute(
                text(
                    "UPDATE tb_camera_authorities SET state=jsonb_set(state,'{counter}','42') WHERE sn='new-device'"
                )
            )
            await connection.execute(
                text("UPDATE tb_devices SET sn='renamed-device' WHERE sn='new-device'")
            )
            assert (
                await connection.execute(
                    select(CameraAuthority.state).where(
                        CameraAuthority.sn == "new-device"
                    )
                )
            ).scalar_one()["counter"] == 42
            await connection.execute(
                insert(Device).values(device_id=3, sn="new-device")
            )
            assert (
                await connection.execute(
                    select(CameraAuthority.state).where(
                        CameraAuthority.sn == "new-device"
                    )
                )
            ).scalar_one()["counter"] == 42
            with pytest.raises(RuntimeError, match="durable"):
                authority_module.downgrade()
    finally:
        async with engine.begin() as connection:
            await connection.execute(DropSchema(schema, cascade=True, if_exists=True))
        await engine.dispose()


@pytest.mark.parametrize("native04", [False, True, "nominal05"])
async def test_real_postgres_actor_takeover_preserves_floors_and_fences_egress(
    monkeypatch,
    native04,
):
    import json
    from pathlib import Path

    from core.camera.runtime import CameraRuntime
    from core.camera.runtime_wire import ADMISSION, ENROLLMENT, digest, validate
    from core.config import settings
    from sqlalchemy import func, update

    assert URL.endswith("/camera_runtime_test")
    monkeypatch.setattr(settings.camera, "monotonic_runtime_enabled", True)
    schema = "camera_actor_" + uuid4().hex
    engine = create_async_engine(
        URL,
        connect_args={"server_settings": {"search_path": schema + ",public"}},
        execution_options={"schema_translate_map": {None: schema}},
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    store = AuthorityStore(sessions)
    sent = []
    sn = "fixture"
    boot = str(uuid4())

    async def send(route, message, ttl):
        assert route == sn and ttl > 0
        validate(message)
        persisted = await store.get(sn)
        assert any(entry["message"] == message for entry in persisted["outbox"])
        sent.append(copy.deepcopy(message))

    async def authority(route, message):
        assert route == sn
        return 60000

    try:
        async with engine.begin() as connection:
            await connection.execute(CreateSchema(schema))
            await connection.run_sync(cast(Table, Device.__table__).create)
            await connection.run_sync(cast(Table, CameraAuthority.__table__).create)
            await connection.run_sync(cast(Table, CameraHistory.__table__).create)
            await connection.execute(insert(Device).values(device_id=1, sn=sn))
            await connection.execute(
                insert(CameraAuthority).values(sn=sn, state=initial_state())
            )
        runtime = CameraRuntime(store, send, authority)
        d = json.loads(
            (
                Path(__file__).resolve().parents[4]
                / "contracts/siplite-camera-v1/fixtures/native_hevc_level51.json"
            ).read_text()
        )["payload"]["descriptor"]
        config = {
            "descriptor": d,
            "binding": {
                "source_id": d["source_id"],
                "physical_camera_mac": "02:00:00:00:00:01",
                "path_generation": "port2/1/1",
                "codec": "h265",
                "descriptor_sha256": digest(d),
            },
        }
        fixture = None
        if native04:
            if native04 == "nominal05":
                from .test_camera_cadence03 import configured, fixture
            else:
                from .test_camera_cadence02 import configured, fixture

            config = configured()
            d = config["descriptor"]
        await runtime.submit(sn, "configure", config)

        async def enroll(owner):
            h = {
                "revision": ENROLLMENT,
                "type": "camera_enrollment_hello",
                "sn": sn,
                "boot_id": boot,
                "enrollment_id": str(uuid4()),
                "admission_high_water": 41,
                "supported_ctl": [ADMISSION],
            }
            if fixture is not None:
                h = {
                    **fixture("hello"),
                    "sn": sn,
                    "boot_id": boot,
                    "enrollment_id": str(uuid4()),
                }
            assert await owner.submit(sn, "incoming", h)
            proof = {
                **sent[-1],
                "type": "camera_enrollment_proof",
                "admission_high_water": 41,
            }
            assert await owner.submit(sn, "incoming", proof)
            return proof

        old_proof = await enroll(runtime)
        from unittest.mock import AsyncMock

        assert sn not in runtime.due
        async with sessions() as session, session.begin():
            await session.execute(
                update(CameraAuthority).values(owner_until=func.now())
            )
        assert sn not in await store.candidates()
        pulse = AsyncMock(return_value=False)
        monkeypatch.setattr("core.camera.changes.alive", pulse)
        assert not (await store.get(sn))["enrolled"]
        pulse.return_value = True
        assert (await store.get(sn))["enrolled"]

        q = await runtime.submit(sn, "readiness", {"sn": sn})
        assert isinstance(q, dict)
        result = {
            k: v for k, v in q.items() if k not in ("issued_at_ms", "expires_at_ms")
        }
        result.update(type="camera_readiness_result", status="ready")
        assert await runtime.submit(sn, "incoming", result)
        command = await runtime.submit(
            sn,
            "start",
            {
                "sn": sn,
                "command_id": str(uuid4()),
                "lease_id": str(uuid4()),
                "stream_instance_id": str(uuid4()),
                "descriptor_sha256": digest(d),
                "readiness_nonce": q["readiness_nonce"],
            },
        )
        assert isinstance(command, dict)
        assert command["admission_seq"] == 42
        if native04 == "nominal05":
            await exercise_notifications(monkeypatch, engine, sessions, schema, command)
        await runtime.submit(sn, "release", {"command_id": command["command_id"]})
        # Reconstruct a legacy row with an unacknowledged command. Its first
        # mutating transaction must preserve the identity and all result IDs.
        from core.camera.runtime_inbox import remember
        from sqlalchemy import delete, select

        async with sessions() as session, session.begin():
            hot, context = (
                await session.execute(
                    select(CameraAuthority.state, CameraAuthority.issuer_context)
                )
            ).one()
            assert hot["version"] == 4 and "configured" not in hot
            assert context and "start" in context and "active" not in context
            compact = combine(hot, context)
            assert (
                compact
                and compact["version"] == 3
                and "commands" not in compact
                and "results" not in compact
            )
            legacy = {**compact, "version": 2, "commands": {}, "results": {}}
            for record in await session.scalars(select(CameraHistory)):
                legacy[record.kind][record.key] = record.payload
            await session.execute(delete(CameraHistory))
            await session.execute(
                update(CameraAuthority).values(state=legacy, issuer_context=None)
            )
        with pytest.raises(RuntimeError, match="cancel transfer"):
            async with store.locked(sn):
                raise RuntimeError("cancel transfer")
        assert await store.get(sn) == legacy
        async with store.locked(sn):
            pass
        key = command["command_id"]
        assert await store.poll(sn, key, ack=True) is None
        ack = {
            k: command[k]
            for k in ("sn", "command_id", "lease_id", "stream_instance_id")
        }
        ack["result"] = "started"
        # Successful receipt changes only history. It cannot issue, enqueue,
        # rebase a lease or move the owner clock in the HTTP/CTL process.
        client = CameraRuntime(store=store, owns_issuer=False)
        before_ack = await store.get(sn)
        assert sn not in await store.candidates()
        assert not await client.accept_ack(sn, {**ack, "lease_id": str(uuid4())})
        assert await store.poll(sn, key, ack=True) is None
        assert await client.accept_ack(sn, ack)
        assert await client.accept_ack(sn, ack)
        assert await store.get(sn) == before_ack
        assert await store.poll(sn, key, ack=True)
        assert await runtime.accept_ack(sn, ack)
        assert await runtime.accept_ack(sn, ack)
        assert not await runtime.accept_ack(sn, {**ack, "lease_id": str(uuid4())})
        received = await store.poll(sn, key, ack=True)
        assert received and received["commands"][key]["ack"] == ack
        if native04 is False:
            from core.camera.runtime_wire import CameraRuntimeCommand

            monkeypatch.setattr("core.camera.runtime.retain_live", AsyncMock())
            from sqlalchemy import event

            # Reopen an existing live v3 row, including both history indexes.
            async with sessions() as session, session.begin():
                hot, context = (
                    await session.execute(
                        select(CameraAuthority.state, CameraAuthority.issuer_context)
                    )
                ).one()
                await session.execute(
                    update(CameraAuthority).values(
                        state=combine(hot, context), issuer_context=None
                    )
                )
            snapshot = await store.get(sn)
            assert context is not None
            async with store.locked(sn):
                pass
            assert await store.get(sn) == snapshot
            async with sessions() as session:
                assert (
                    await session.scalar(select(CameraAuthority.issuer_context))
                    == context
                )
            updates = []

            def trace(conn, cursor, statement, params, ctx, many):
                # The disposable schema qualifies the table on PostgreSQL.
                if (
                    statement.startswith("UPDATE ")
                    and "tb_camera_authorities" in statement.partition(" SET ")[0]
                ):
                    updates.append(statement)

            event.listen(engine.sync_engine, "before_cursor_execute", trace)
            await asyncio.sleep(0.06)
            live = await runtime.submit(
                sn,
                "renew_live",
                {
                    **{k: command[k] for k in ("sn", "lease_id", "stream_instance_id")},
                    "contract_version": 3,
                    "media_clock_id": str(uuid4()),
                },
            )
            assert isinstance(live, dict)
            key2 = live["command_id"]
            assert await store.poll(sn, key2, ack=True) is None
            with pytest.raises(ValueError, match="camera_command_retired"):
                await store.poll(sn, str(uuid4()), ack=False, renewing=True)
            receipt = {**ack, "command_id": key2, "result": "renewed"}
            assert await client.accept_ack(sn, receipt)
            assert await client.accept_ack(sn, receipt)
            assert (
                await client.wait_ack(CameraRuntimeCommand(live), timeout=1)
            ).result == "renewed"
            current = await store.get(sn)
            assert current["active"]["renewal"]["ack"] == receipt
            event.remove(engine.sync_engine, "before_cursor_execute", trace)
            # Enqueue, issue and ACK. Broker confirmation needs no separate write.
            assert len(updates) == 3
            assert not current["outbox"]
            assert all("issuer_context" not in sql for sql in updates)
            async with sessions() as session:
                hot, after = (
                    await session.execute(
                        select(CameraAuthority.state, CameraAuthority.issuer_context)
                    )
                ).one()
                assert hot["active"]["renewal"]["ack"] == receipt and after == context
                for invalid in (
                    None,
                    {**context, "active": None},
                    {k: v for k, v in context.items() if k != "start"},
                ):
                    with pytest.raises(ValueError, match="authority_corrupt"):
                        combine(hot, invalid)
            for index in ("command_order", "result_order"):
                assert current[index] == snapshot[index]
        from sqlalchemy import event

        statements = []

        def capture(conn, cursor, statement, params, context, many):
            if "tb_camera_history" in statement:
                statements.append(statement)

        event.listen(engine.sync_engine, "before_cursor_execute", capture)
        try:
            async with store.locked(sn) as (row, _):
                for _ in range(65):
                    job = str(uuid4())
                    row.state["results"][job] = {"value": True}
                    remember(row.state, "result", job)
            assert len(statements) == 1
            assert "DELETE FROM" in statements[0] and "INSERT INTO" in statements[0]
            assert await store.poll(sn, key, ack=True)
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", capture)
        async with sessions() as session:
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(CameraHistory)
                    .where(CameraHistory.kind == "results")
                )
                == 64
            )
        before = await store.get(sn)
        if native04 == "nominal05":
            from .camera_worker_recycle import assert_web_recycles_while_issuer_survives

            await assert_web_recycles_while_issuer_survives(runtime, store, sn)
        async with sessions() as session, session.begin():
            await session.execute(
                update(CameraAuthority).values(
                    owner_until=func.now() - __import__("datetime").timedelta(seconds=1)
                )
            )
        assert sn in await store.candidates()
        successor = CameraRuntime(store, send, authority)
        await successor.pump(sn)
        state = await store.get(sn)
        assert (
            state["generation"] == before["generation"] + 1 and state["counter"] == 42
        )
        assert (
            state["epoch"] != before["epoch"]
            and not state["active"]
            and not state["enrolled"]
        )
        count = len(sent)
        await runtime.flush(sn)
        assert len(sent) == count
        assert not await successor.submit(sn, "incoming", old_proof)
        await enroll(successor)
        assert sent[-1]["admission_floor"] == 42
        new = await successor.submit(sn, "readiness", {"sn": sn})
        assert isinstance(new, dict)
        assert new["admission_seq"] == 43
    finally:
        async with engine.begin() as connection:
            await connection.execute(DropSchema(schema, cascade=True, if_exists=True))
        await engine.dispose()


async def test_camera_observation_scopes_and_optional_telemetry(monkeypatch):
    from unittest.mock import AsyncMock, Mock

    from api.internal_v1.devices import camera_observation, lease_registry
    from core.models.devices import (
        DeviceConnection,
        DeviceGauge,
        DeviceOrgBind,
        DeviceTag,
    )
    from fastapi import HTTPException
    from sqlalchemy import update
    from sqlalchemy.schema import CreateTable

    assert URL.endswith("/camera_runtime_test")
    schema = "observation_" + uuid4().hex
    engine = create_async_engine(
        URL, execution_options={"schema_translate_map": {None: schema}}
    )
    active = AsyncMock(return_value=None)
    monkeypatch.setattr(lease_registry, "get_active", active)
    try:
        async with async_sessionmaker(engine)() as session:
            await session.execute(CreateSchema(schema))
            for model in (
                Device,
                DeviceConnection,
                DeviceGauge,
                DeviceOrgBind,
                DeviceTag,
            ):
                await session.execute(
                    CreateTable(
                        cast(Table, model.__table__), include_foreign_key_constraints=[]
                    )
                )
            await session.execute(insert(Device).values(device_id=7, sn="camera"))
            await session.execute(insert(DeviceOrgBind).values(device_id=7, org_id=9))
            for org, device, sn in [(9, 7, "camera"), (0, 7, "camera")]:
                with pytest.raises(HTTPException) as error:
                    await camera_observation(session, org, device, sn)
                assert error.value.status_code == 404
            await session.execute(
                insert(DeviceTag).values(device_id=7, tag="camera", value="openipc")
            )
            for org, device, sn in [
                (10, 7, "camera"),
                (9, 8, "camera"),
                (9, 7, "other"),
            ]:
                with pytest.raises(HTTPException) as error:
                    await camera_observation(session, org, device, sn)
                assert error.value.status_code == 404
            active.assert_not_awaited()
            result = await camera_observation(session, 9, 7, "camera")
            assert (
                not result["terminal_online"]
                and not result["items"]
                and not result["lease_active"]
            )
            await session.execute(
                insert(DeviceConnection).values(
                    device_id=7, app_connect=True, is_blocked=False
                )
            )
            payload = {"300": [{"450": {"revision": 1}}]}
            await session.execute(
                insert(DeviceGauge).values(device_id=7, type="84", gauges=payload)
            )
            active.return_value = Mock(is_active=Mock(return_value=True))
            result = await camera_observation(session, 9, 7, "camera")
            assert result["terminal_online"] and result["lease_active"]
            assert (
                result["items"][0]["gauges"] == payload
                and result["items"][0]["updated_at"]
            )
            await session.execute(update(DeviceConnection).values(is_blocked=True))
            await session.execute(update(DeviceGauge).values(is_deleted=True))
            result = await camera_observation(session, 9, 7, "camera")
            assert not result["terminal_online"] and not result["items"]
            await session.execute(update(DeviceTag).values(is_deleted=True))
            with pytest.raises(HTTPException):
                await camera_observation(session, 9, 7, "camera")
            # Closing the uncommitted transaction also drops the disposable schema.
    finally:
        await engine.dispose()


async def test_console_command_recovered_from_committed_events():
    from datetime import UTC, datetime

    from core.models.remote_sessions import RemoteSessionEvent
    from core.schemas.remote_sessions import RemoteSessionEventType as Kind
    from core.services.remote_session_event_service import RemoteSessionEventService

    assert URL.endswith("/camera_runtime_test")
    schema = "console_" + uuid4().hex
    engine = create_async_engine(
        URL, execution_options={"schema_translate_map": {None: schema}}
    )
    factory = async_sessionmaker(engine)
    table = cast(Table, RemoteSessionEvent.__table__)
    try:
        async with engine.begin() as conn:
            await conn.execute(CreateSchema(schema))
            await conn.run_sync(table.create)
        async with factory() as writer, factory() as reader:

            async def record(command, kind):
                await writer.execute(
                    insert(table).values(
                        event_id=uuid4().hex,
                        occurred_at=datetime.now(UTC),
                        sn="test",
                        session_id="console",
                        event_type=kind,
                        payload={"command_id": command},
                    )
                )
                await writer.commit()

            query = RemoteSessionEventService.get_in_flight_command
            await record("old", Kind.CONSOLE_COMMAND_STARTED)
            await record("old", Kind.CONSOLE_COMMAND_TIMED_OUT)
            await record("current", Kind.CONSOLE_COMMAND_STARTED)
            await record("old", Kind.CONSOLE_COMMAND_COMPLETED)
            command = await query(reader, "console")
            assert command and command.payload["command_id"] == "current"
            assert await query(reader, "another") is None
            await record("current", Kind.CONSOLE_COMMAND_COMPLETED)
            assert await query(reader, "console") is None
    finally:
        async with engine.begin() as conn:
            await conn.execute(DropSchema(schema, cascade=True, if_exists=True))
        await engine.dispose()


async def exercise_notifications(monkeypatch, engine, sessions, schema, command):
    import importlib.util
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from core.camera.reconciliation import CameraChecks
    from core.models import db_helper
    from core.models.devices import DeviceConnection, DeviceGauge
    from sqlalchemy import delete, text, update

    from .test_camera_cadence03 import gauge

    path = next(
        (Path(__file__).resolve().parents[3] / "alembic/versions").glob(
            "*0017_camera_changes.py"
        )
    )
    spec = importlib.util.spec_from_file_location("camera_changes", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def migrate(conn):
        monkeypatch.setattr(module, "op", Operations(MigrationContext.configure(conn)))
        module.upgrade()

    async with engine.begin() as conn:
        await conn.execute(text('SET LOCAL search_path = "' + schema + '", public'))
        for model in (DeviceConnection, DeviceGauge):
            await conn.run_sync(cast(Table, model.__table__).create)
        await conn.run_sync(migrate)
        await conn.execute(
            insert(DeviceConnection).values(
                device_id=1, app_connect=True, is_blocked=False
            )
        )
        await conn.execute(
            insert(DeviceGauge).values(device_id=1, type="84", gauges=gauge())
        )
    check = CameraChecks()

    async def wait_for(predicate):
        async with asyncio.timeout(3):
            while not predicate():
                await asyncio.sleep(0.01)

    with monkeypatch.context() as patch:
        patch.setattr(db_helper, "engine", engine)
        patch.setattr(db_helper, "session_factory", sessions)
        check.interest.set()
        task = asyncio.create_task(check.listen())
        try:
            await wait_for(lambda: check.online)
            assert await check.valid(1, command, True)
            assert 1 in check.entries
            async with engine.begin() as conn:
                await conn.execute(update(DeviceConnection).values(is_blocked=True))
                assert 1 in check.entries
                await conn.rollback()
            async with engine.begin() as conn:
                await conn.execute(
                    update(DeviceGauge).values(gauges=DeviceGauge.gauges)
                )
                await conn.execute(update(DeviceConnection).values(app_connect=True))
                await conn.execute(
                    update(CameraAuthority).values(state=CameraAuthority.state)
                )
            await asyncio.sleep(0.05)
            assert 1 in check.entries
            async with engine.begin() as conn:
                await conn.execute(update(DeviceConnection).values(is_blocked=True))
            await wait_for(lambda: 1 not in check.entries)
            assert not await check.valid(1, command, True)
            async with engine.begin() as conn:
                await conn.execute(update(DeviceConnection).values(is_blocked=False))
            await asyncio.sleep(0.05)
            assert await check.valid(1, command, True)
            async with engine.begin() as conn:
                await conn.execute(
                    update(CameraAuthority).values(
                        issuer_context=CameraAuthority.issuer_context
                    )
                )
            await wait_for(lambda: 1 not in check.entries)
            assert await check.valid(1, command, True)
            async with engine.begin() as conn:
                await conn.execute(delete(DeviceGauge))
            await wait_for(lambda: 1 not in check.entries)
            assert not await check.valid(1, command, True)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            assert not check.online and not check.entries
