"""Cost and correctness boundaries for the camera hot paths."""

import asyncio
import gc
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4
from weakref import ref

import pytest
from core.camera.authority_state import load_state
from core.camera.changes import listen, notify, subscribe, wait, wake
from core.camera.control import camera_control
from core.camera.runtime_state import initial_state
from core.camera.runtime_store import AuthorityStore
from core.redis_helper import redis_helper
from core.remote_input.video_control import (
    VideoStore,
    _check_video_field,
    video_control,
)
from fakeredis.aioredis import FakeRedis
from pydantic import ValidationError

pytestmark = pytest.mark.anyio
ROOT = Path(__file__).resolve().parents[4]


@pytest.mark.skipif(os.name == "nt", reason="Gunicorn runs on the Linux builder")
def test_volume_does_not_restart_the_subscriber():
    from core.gunicorn.app_options import get_app_options

    assert get_app_options("localhost", 8000, 30, 1, "info")["max_requests"] == 0


def test_identical_fields_only_reuse_schema_checks():
    cap = json.loads(
        (ROOT / "contracts/hevc-v2/fixtures/capabilities.json").read_text()
    )["payload"]["video_capabilities"]
    store = VideoStore()
    raw = json.dumps({"capability": cap, "count": 1})
    _check_video_field.cache_clear()
    store.decode(raw)["capability"].clear()
    actual = store.decode(json.dumps({"capability": cap, "count": 2}))
    assert actual == {"capability": cap, "count": 2}
    assert _check_video_field.cache_info().hits == 1
    cap["admission_clock"] = False
    for _ in range(2):
        with pytest.raises(ValidationError):
            store.decode(json.dumps({"capability": cap}))
    assert _check_video_field.cache_info().currsize == 1


async def test_joint_scan_filters_inactive_and_claims(monkeypatch):
    client = FakeRedis(decode_responses=True)
    monkeypatch.setattr(VideoStore, "client", property(lambda _: client))
    desktop, camera = AsyncMock(), AsyncMock()
    monkeypatch.setattr(video_control, "reconcile", desktop)
    monkeypatch.setattr(camera_control, "reconcile", camera)
    key = video_control.store.key
    for i in range(85):
        await client.set(key(str(i)), '{"stream":{"state":"stopped"}}')
    await client.set(key("a:stream:claim"), "1")
    await client.set(key("a"), '{"camera_stream":{"state":"starting"}}')
    await client.set(key("b"), '{"stream":{"state":"running"}}')
    await video_control.cleanup(None, None)
    desktop.assert_awaited_once_with("b", None, None)
    camera.assert_awaited_once_with("a", None, None)
    await client.aclose()


async def test_signal_is_scoped_and_fans_out_to_current_waiters():
    a, b = subscribe("a"), subscribe("a")
    other = subscribe("other")
    wake("a")
    assert a.is_set() and b.is_set() and not other.is_set()
    assert not subscribe("a").is_set()
    released = ref(other)
    del other
    gc.collect()
    assert released() is None


async def test_lost_signal_has_a_bounded_fallback():
    async with asyncio.timeout(1):
        await wait(subscribe("lost"), 50)


async def test_pubsub_wakes_without_returning_authority(monkeypatch):
    client = FakeRedis(decode_responses=True)
    monkeypatch.setattr(redis_helper, "get_client", lambda: client)
    listener = asyncio.create_task(listen())
    try:
        async with asyncio.timeout(2):
            event = subscribe("fixture")
            while not event.is_set():
                await asyncio.sleep(0.01)
                await notify("fixture")
    finally:
        listener.cancel()
        with pytest.raises(asyncio.CancelledError):
            await listener
        await client.aclose()


def test_detached_validation_still_checks_fences_and_shared_copy():
    original = initial_state()
    assert load_state(original)["commands"] is not original["commands"]
    assert load_state(original, detached=True) is original
    original["counter"] = -1
    with pytest.raises(ValueError, match="authority_corrupt"):
        load_state(original, detached=True)


@pytest.mark.skipif(
    not os.getenv("CAMERA_RUNTIME_TEST_DB_URL"), reason="isolated PostgreSQL only"
)
async def test_poll_reads_only_committed_valid_results():
    from typing import cast

    from core.models.camera_authority import CameraAuthority, CameraHistory
    from core.models.devices import Device
    from sqlalchemy import Table, insert, update
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.schema import CreateSchema, DropSchema

    url = os.environ["CAMERA_RUNTIME_TEST_DB_URL"]
    assert url.endswith("/camera_runtime_test")
    schema = "cpu_" + uuid4().hex
    engine = create_async_engine(
        url, execution_options={"schema_translate_map": {None: schema}}
    )
    store = AuthorityStore(async_sessionmaker(engine, expire_on_commit=False))
    key = str(uuid4())
    state = initial_state()
    try:
        async with engine.begin() as conn:
            await conn.execute(CreateSchema(schema))
            await conn.run_sync(cast(Table, Device.__table__).create)
            await conn.run_sync(cast(Table, CameraAuthority.__table__).create)
            await conn.run_sync(cast(Table, CameraHistory.__table__).create)
            await conn.execute(insert(Device).values(device_id=1, sn="fixture"))
            await conn.execute(
                insert(CameraAuthority).values(sn="fixture", state=state)
            )
        with pytest.raises(ValueError, match="not_provisioned"):
            await store.poll("absent", key, ack=False)
        assert await store.poll("fixture", key, ack=False) is None
        assert await store.poll("fixture", key, ack=True) == state
        async with store.locked("fixture") as (row, _):
            row.state["results"][key] = {"value": False}
            row.state["result_order"].append(key)
            assert await store.poll("fixture", key, ack=False) is None
        completed = await store.poll("fixture", key, ack=False)
        assert completed and completed["results"][key] == {"value": False}
        async with engine.begin() as conn:
            await conn.execute(
                update(CameraAuthority).values(state={**completed, "counter": -1})
            )
        with pytest.raises(ValueError, match="authority_corrupt"):
            await store.poll("fixture", key, ack=False)
    finally:
        async with engine.begin() as conn:
            await conn.execute(DropSchema(schema, cascade=True, if_exists=True))
        await engine.dispose()
