"""The cache can validate structure, never stream freshness or permission."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import core.camera.runtime as module
import pytest
from core.camera.native_contract import MEDIA14, _check_static, validate14
from core.camera.projection import (
    CameraCapabilityView14,
    _checked_gauge,
    camera_capability,
)
from core.config import settings

from .test_camera_cadence03 import gauge


@pytest.mark.anyio
async def test_cached_camera_projection_rechecks_status_time_and_content():
    connection = SimpleNamespace(app_connect=True, is_blocked=False)
    snapshot = SimpleNamespace(gauges=gauge(25), updated_at=datetime.now(UTC))

    async def read():
        session = SimpleNamespace(scalar=AsyncMock(side_effect=[connection, snapshot]))
        result = await camera_capability(
            session,
            1,
            authorized_sn="fixture",
            native=True,
            media_version=3,
            camera_revision=MEDIA14,
        )

        assert isinstance(result, CameraCapabilityView14)
        return result

    _checked_gauge.cache_clear()
    _check_static.cache_clear()
    first = await read()
    assert first.fresh and first.main_app_online
    assert first.camera_observation
    first.camera_observation.clear()
    connection.is_blocked = True
    snapshot.updated_at -= timedelta(seconds=31)
    second = await read()
    assert not second.fresh and not second.main_app_online
    assert (
        second.camera_observation
        and second.camera_observation["actual_track"]["fps"] == 25
    )
    assert _checked_gauge.cache_info().hits == 1
    assert _check_static.cache_info().hits
    broken = {**second.camera_observation, "geometry_generation": False}
    with pytest.raises(ValueError):
        validate14("camera_observation", broken)
    snapshot.gauges = gauge(120)
    snapshot.updated_at = datetime.now(UTC)
    third = await read()
    assert (
        third.camera_observation
        and third.camera_observation["actual_track"]["fps"] == 120
    )
    assert _checked_gauge.cache_info().misses == 2


@pytest.mark.anyio
async def test_repair_does_not_consume_concurrent_hint_or_deadline(monkeypatch):
    monkeypatch.setattr(settings.camera, "monotonic_runtime_enabled", True)
    actor = module.CameraRuntime(
        store=SimpleNamespace(candidates=AsyncMock(return_value=["repair"])),
        monotonic=lambda: 50,
    )
    pump = AsyncMock()
    monkeypatch.setattr(actor, "pump", pump)
    calls = 0

    async def wait(_):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise asyncio.CancelledError
        actor.due["due"] = 50
        return {"wake", "repair"}

    clock = SimpleNamespace(monotonic=lambda: 1.0 + 5.0 * calls)
    monkeypatch.setattr(module, "time", clock)
    with pytest.raises(asyncio.CancelledError):
        await module.camera_runtime_loop(actor, wait)
    assert sorted(c.args[0] for c in pump.await_args_list) == [
        "due",
        "repair",
        "repair",
        "wake",
    ]
