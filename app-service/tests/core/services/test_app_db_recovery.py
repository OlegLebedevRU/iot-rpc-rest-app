"""Driver, HTTP and MQTT failure boundaries for app1."""

import asyncio
import logging
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import asyncpg
import pytest
from core import db_resilience as db
from core.config import settings
from core.models.db_helper import DatabaseHelper, db_helper
from core.services import device_events_collect as events
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError


def test_classification_preserves_cancellation_and_constraints():
    context = SimpleNamespace(
        sqlalchemy_exception=None,
        is_disconnect=True,
        original_exception=asyncio.CancelledError(),
    )
    assert db.classify_driver_error(context) is None
    context.original_exception = ConnectionResetError()
    context.is_pre_ping = True
    assert db.classify_driver_error(context) is None
    assert not db.temporary_failure(asyncpg.UniqueViolationError())
    assert db.temporary_failure(asyncpg.LockNotAvailableError())


def test_repeated_db_errors_keep_counts_without_traceback():
    trace_filter = db.DatabaseTraceFilter()
    for i, error in enumerate(
        [db.DatabaseUnavailable(), db.DatabaseUnavailable(), ValueError()]
    ):
        record = logging.LogRecord(
            "test", 40, "", 1, "failed", (), (type(error), error, None)
        )
        assert trace_filter.filter(record)
        assert bool(record.exc_info) == (i != 1)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error, count, exception",
    [
        (ConnectionResetError(), 3, db.DatabaseUnavailable),
        (TimeoutError(), 3, db.DatabaseUnavailable),
        (asyncpg.TooManyConnectionsError(), 3, db.DatabaseUnavailable),
        (asyncpg.InvalidPasswordError(), 1, asyncpg.InvalidPasswordError),
        (asyncio.CancelledError(), 1, asyncio.CancelledError),
    ],
)
async def test_connect_limit(monkeypatch, error, count, exception):
    connect = AsyncMock(side_effect=error)
    monkeypatch.setattr(asyncpg, "connect", connect)
    with pytest.raises(exception):
        await db.connect_with_retry()
    assert connect.await_count == count


@pytest.mark.anyio
async def test_forked_pool_keeps_timeouts_and_driver_options(monkeypatch):
    monkeypatch.setattr(settings.db, "pool_size", 12)
    monkeypatch.setattr(settings.db, "max_overflow", 10)
    helper = DatabaseHelper("postgresql+asyncpg://localhost/test?ssl=require")
    factory = helper.session_factory
    for slot, overflow in enumerate((4, 3, 3)):
        helper.split_budget(slot, 2)
        assert factory.kw["bind"] is helper.engine
        pool = helper.engine.pool
        assert (pool.size(), pool._max_overflow) == (4, overflow)
        assert pool.timeout() == 2 and pool._recycle == 300 and pool._pre_ping
    connect = AsyncMock(
        side_effect=[ConnectionResetError(), TimeoutError(), TimeoutError()]
    )
    monkeypatch.setattr(asyncpg, "connect", connect)
    with pytest.raises(db.DatabaseUnavailable):
        async with factory() as session:
            await session.execute(text("SELECT 1"))
    assert connect.await_count == 3
    opts = connect.await_args.kwargs
    assert (opts["timeout"], opts["command_timeout"], opts["ssl"]) == (2, 10, "require")
    assert pool.checkedout() == 0
    await helper.dispose()


def test_http_readiness_and_unknown_commit(monkeypatch):
    from create_api_app import create_app

    app = create_app()
    engine = MagicMock()
    monkeypatch.setattr(db_helper, "engine", engine)
    execute = engine.connect.return_value.__aenter__.return_value.execute
    execute.side_effect = [db.DatabaseUnavailable(), None]
    submit = AsyncMock(side_effect=db.DatabaseUnavailable("private"))

    @app.api_route("/test-unavailable", methods=["POST", "GET"])
    async def unavailable():
        await submit()

    client = TestClient(app)
    assert client.get("/ready").status_code == 503
    assert client.get("/docs").status_code == 200
    assert client.get("/ready").status_code == 200
    response = client.post("/test-unavailable")
    assert response.status_code == 503
    assert response.json() == {"detail": "database_unavailable"}
    assert "retry-after" not in response.headers
    submit.assert_awaited_once()
    assert client.get("/test-unavailable").headers["retry-after"] == "5"


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["recovered", "lookup", "commit", "duplicate"])
async def test_event_failure_boundary(monkeypatch, failure):
    lookup = AsyncMock(
        side_effect=[
            db.DatabaseUnavailable(),
            db.DatabaseUnavailable(),
            db.DatabaseUnavailable() if failure == "lookup" else 7,
        ]
    )
    save = AsyncMock(return_value=failure != "duplicate")
    if failure == "commit":
        save.side_effect = db.DatabaseUnavailable()
    eva, publish, session = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(events.DeviceRepo, "get_device_id", lookup)
    monkeypatch.setattr(events.EventRepository, "add_event", save)
    monkeypatch.setattr(events, "send_eva", eva)
    monkeypatch.setattr(events.topic_publisher, "publish", publish)
    sleep = AsyncMock()
    monkeypatch.setattr(events.asyncio, "sleep", sleep)
    corr = uuid4()
    msg = SimpleNamespace(
        body=b"{}",
        headers={
            "event_type_code": "13",
            "dev_event_id": "45",
            "dev_timestamp": "1700000000",
        },
    )
    operation = events.DeviceEventsCollect(session, "test").add(msg, corr)
    failed = failure in {"lookup", "commit"}
    if failed:
        with pytest.raises(db.DatabaseUnavailable):
            await operation
    else:
        await operation
    assert lookup.await_count == 3
    assert session.rollback.await_count == sleep.await_count == 2
    assert save.await_count == int(failure != "lookup")
    assert publish.await_count == int(failure == "recovered")
    eva.assert_awaited_once_with(
        sn="test",
        event_type_code=13,
        dev_event_id=45,
        corr_id=corr,
        status="error" if failed else "success",
    )


@pytest.mark.anyio
@pytest.mark.skipif(
    not os.getenv("APP1_TEST_DB_URL"), reason="disposable PostgreSQL required"
)
async def test_real_pool_timeout_command_disconnect_and_recovery():
    url = os.environ["APP1_TEST_DB_URL"]
    assert url.endswith("/app1_test")
    helper = DatabaseHelper(
        url,
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.1,
        connect_args={"command_timeout": 0.3},
    )
    try:
        async with helper.engine.connect() as held:
            pid = await held.scalar(text("SELECT pg_backend_pid()"))
            with pytest.raises(db.DatabaseUnavailable):
                async with helper.engine.connect():
                    pytest.fail("Pool exceeded configured budget")
        # Drop a checked-in connection. Pre-ping must repair it on first use.
        admin = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:"))
        try:
            assert await admin.fetchval("SELECT pg_terminate_backend($1, 2000)", pid)
        finally:
            await admin.close()
        async with helper.engine.connect() as recovered:
            assert await recovered.scalar(text("SELECT pg_backend_pid()")) != pid
        for sql in (
            "SELECT pg_sleep(5)",
            "SELECT pg_terminate_backend(pg_backend_pid())",
        ):
            with pytest.raises(db.DatabaseUnavailable):
                async with helper.engine.begin() as conn:
                    await conn.execute(text(sql))
            async with helper.engine.connect() as conn:
                assert await conn.scalar(text("SELECT 1")) == 1
        with pytest.raises(IntegrityError):
            async with helper.engine.begin() as conn:
                await conn.execute(
                    text("CREATE TEMP TABLE test_db (id int PRIMARY KEY)")
                )
                await conn.execute(text("INSERT INTO test_db VALUES (1), (1)"))
        assert helper.engine.pool.checkedout() == 0
    finally:
        await helper.dispose()
