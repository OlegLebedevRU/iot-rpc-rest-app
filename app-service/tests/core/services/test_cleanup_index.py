"""Deadlines are discovery hints. Only live data can authorize or revoke."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from core.remote_input.leases import LEASE_DUE, RedisLeaseRegistry
from core.remote_input.video_control import LIVE_VIDEO, VideoStore, video_control
from fakeredis.aioredis import FakeRedis

pytestmark = pytest.mark.anyio


async def test_due_rechecks_renewal_and_disconnect_without_scan(monkeypatch):
    client = FakeRedis(decode_responses=True)
    monkeypatch.setattr(RedisLeaseRegistry, "_client", property(lambda _: client))
    registry = RedisLeaseRegistry()
    lease = await registry.acquire(
        org_id=1,
        device_id=1,
        sn="test",
        owner_user_id="owner",
        owner_role="user",
        ttl_sec=60,
        scope="input",
    )
    lid = str(lease.lease_id)
    key = f"l4d:lease:{lid}"
    assert await client.zscore(LEASE_DUE, lid)
    await client.delete(LEASE_DUE)
    await registry.cleanup_expired()
    assert await client.zscore(LEASE_DUE, lid)
    monkeypatch.setattr(client, "scan", AsyncMock(side_effect=AssertionError))
    await client.zadd(LEASE_DUE, {lid: 0})
    await registry.touch(lease.lease_id, 60)
    assert not await registry.cleanup_expired(full=False)
    assert await client.zscore(LEASE_DUE, lid)
    past = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    await client.hset(key, mapping={"ws_disconnected_at": past, "ws_connected": "0"})
    await client.zadd(LEASE_DUE, {lid: 0})
    expired = await registry.cleanup_expired(full=False)
    assert expired[0][1] == "ws_disconnect_timeout"
    assert await client.zscore(LEASE_DUE, lid) is None
    await client.aclose()


async def test_index_recovers_live_only_and_removes_expired(monkeypatch):
    client = FakeRedis(decode_responses=True)
    monkeypatch.setattr(VideoStore, "client", property(lambda _: client))
    desktop = AsyncMock()
    monkeypatch.setattr(video_control, "reconcile", desktop)
    sn = str(uuid4())
    key = video_control.store.key(sn)
    await client.set(key, json.dumps({"stream": {"state": "running"}}))
    await video_control.cleanup(None, None)
    assert await client.sismember(LIVE_VIDEO, sn)
    monkeypatch.setattr(client, "scan", AsyncMock(side_effect=AssertionError))
    await video_control.cleanup(None, None, full=False)
    assert desktop.await_count == 2
    await client.delete(key)
    await video_control.cleanup(None, None, full=False)
    assert not await client.sismember(LIVE_VIDEO, sn)
    await client.aclose()
