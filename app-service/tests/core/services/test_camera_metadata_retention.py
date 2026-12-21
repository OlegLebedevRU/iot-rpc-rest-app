"""Camera record retention follows validated renewal, never grants authority."""

import asyncio
import copy
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import core.camera.runtime as issuer
import pytest
from core.camera.control import camera_control, epoch_of
from core.camera.runtime_wire import ADMISSION
from core.remote_input.pending import PendingCommandRegistry
from core.remote_input.presence import PresenceRegistry
from core.remote_input.service import RemoteInputService
from core.remote_input.video_control import video_control
from fastapi import HTTPException

from . import test_camera_media_clock as clock_tests
from . import test_camera_runtime as runtime_tests
from .test_camera_media3 import configured

environment = runtime_tests.environment
clock_env = clock_tests.clock_env


@pytest.fixture
async def camera_env(clock_env, monkeypatch):
    import core.camera.media_clock as clocks

    e = clock_env
    monkeypatch.setattr(clocks, "camera_media_clock", e.clock)
    initial = await e.clock.export(e.lease, initialize=True)
    e.lease.stream_instance_id = uuid4()
    e.lease.stream_state = "running"
    e.lease.stream_mode = "usb-camera"
    assert await e.clock.save_stream(e.lease, None)
    body = {
        "contract_version": 3,
        "session_id": str(uuid4()),
        "operation_id": str(uuid4()),
        "lease_id": str(e.lease.lease_id),
        "lease_expires_at": initial.media_lease_expires_at,
        "publisher": {
            "sn": e.lease.sn,
            "stream_instance_id": str(e.lease.stream_instance_id),
        },
        "descriptor": configured("low")["descriptor"],
    }
    record = {
        "version": 2,
        "state": "running",
        "start": body,
        "admission_revision": ADMISSION,
        "media_clock_id": initial.media_clock_id,
    }
    key = video_control.store.key(e.lease.sn)
    await e.clock.client.set(key, json.dumps({"camera_stream": record}), ex=300)

    async def submit(sn, action, value):
        assert action == "renew_live" and sn == e.lease.sn
        await issuer.retain_live(value)
        return {
            "sn": sn,
            "type": "lease_renew",
            "command_id": str(uuid4()),
            "lease_id": value["lease_id"],
            "stream_instance_id": value["stream_instance_id"],
            "expires_at_ms": e.tick[0] + 60000,
        }

    actor = AsyncMock(side_effect=submit)
    monkeypatch.setattr(issuer.camera_runtime, "submit", actor)
    sender = AsyncMock()
    monkeypatch.setattr("core.remote_input.service.send_ctl_command", sender)
    service = RemoteInputService(
        leases=e.registry, presence=PresenceRegistry(), pending=PendingCommandRegistry()
    )
    yield SimpleNamespace(
        e=e, key=key, record=record, service=service, actor=actor, sender=sender
    )
    await e.clock.client.delete(key)


async def keepalive(env):
    return await env.service.keepalive_lease(
        env.e.lease.lease_id,
        org_id=1,
        caller_user_id="owner",
        caller_session_id="session",
    )


@pytest.mark.anyio
async def test_live_camera_survives_620_seconds_without_changing_start_or_budget(
    camera_env, monkeypatch
):
    env = camera_env
    e = env.e
    redis_time = [time.time()]
    monkeypatch.setattr(time, "time", lambda: redis_time[0])
    original = copy.deepcopy(env.record)
    for _ in range(124):
        redis_time[0] += 5
        e.tick[0] += 5000
        e.wall[0] += 5000
        await keepalive(env)
        stored = await camera_control.record(e.lease.sn)
        assert stored is not None
        assert stored["start"] == original["start"]
        assert stored["media_clock_id"] == original["media_clock_id"]
        assert 299 <= await e.clock.client.ttl(env.key) <= 300
        assert (
            59000
            <= await e.clock.client.pttl(f"l4d:lease:active:{e.lease.sn}")
            <= 60000
        )
    assert env.actor.await_count == 124
    env.sender.assert_not_awaited()
    assert await camera_control.record(e.lease.sn) == original
    assert (await e.clock.export(e.lease)).media_clock_id == original["media_clock_id"]


@pytest.mark.anyio
@pytest.mark.parametrize("fault", ["missing", "stopped", "other_lease", "other_stream"])
async def test_bound_camera_missing_or_mismatched_record_fails_before_touch(
    camera_env, monkeypatch, fault
):
    env = camera_env
    record = copy.deepcopy(env.record)
    if fault == "missing":
        await env.e.clock.client.delete(env.key)
    else:
        if fault == "stopped":
            record["state"] = "stopped"
        elif fault == "other_lease":
            record["start"]["lease_id"] = str(uuid4())
        else:
            record["start"]["publisher"]["stream_instance_id"] = str(uuid4())
        await env.e.clock.client.set(
            env.key, json.dumps({"camera_stream": record}), ex=10
        )
    key = f"l4d:lease:{env.e.lease.lease_id}"
    before = await env.e.clock.client.hgetall(key)
    with pytest.raises(HTTPException) as exc:
        await keepalive(env)
    assert exc.value.status_code == 409
    assert await env.e.clock.client.hgetall(key) == before
    env.actor.assert_not_awaited()
    env.sender.assert_not_awaited()


@pytest.mark.anyio
async def test_replacement_during_touch_cannot_fall_back_to_legacy_publish(
    camera_env, monkeypatch
):
    env = camera_env
    original_touch = env.e.clock.touch
    replacement = copy.deepcopy(env.record)
    replacement["start"]["publisher"]["stream_instance_id"] = str(uuid4())

    async def touch(*args):
        value = await original_touch(*args)
        await env.e.clock.client.set(
            env.key, json.dumps({"camera_stream": replacement}), ex=7
        )
        return value

    monkeypatch.setattr(env.e.clock, "touch", touch)
    with pytest.raises(HTTPException) as exc:
        await keepalive(env)
    assert exc.value.status_code == 409
    env.actor.assert_not_awaited()
    env.sender.assert_not_awaited()
    assert await env.e.clock.client.ttl(env.key) <= 7


async def retain(env):
    import hashlib

    epoch = epoch_of(env.record)
    await issuer.retain_live(
        dict(
            epoch.identity,
            start_hash=hashlib.sha256(epoch.start_json.encode()).hexdigest(),
            media_clock_id=epoch.media_clock_id,
        )
    )


@pytest.mark.anyio
@pytest.mark.parametrize("fault", ["stop", "stopping", "replace", "clock", "revoke"])
async def test_retention_guard_cannot_touch_concurrent_stop_replacement_or_revocation(
    camera_env, monkeypatch, fault
):
    env = camera_env
    e = env.e
    replacement = copy.deepcopy(env.record)
    if fault == "stop":
        replacement["state"] = "stopped"
    elif fault == "stopping":
        replacement["state"] = "stopping"
    elif fault == "replace":
        replacement["start"]["descriptor"]["descriptor_revision"] = str(uuid4())
    elif fault == "clock":
        replacement["media_clock_id"] = str(uuid4())
    await e.clock.client.set(env.key, json.dumps({"camera_stream": replacement}), ex=7)
    if fault == "revoke":
        await e.clock.client.delete(f"l4d:lease:active:{e.lease.sn}")
    with pytest.raises(ValueError, match="camera_stream_not_live"):
        await retain(env)
    assert await e.clock.client.ttl(env.key) <= 7
    assert await camera_control.record(e.lease.sn) == replacement


@pytest.mark.anyio
async def test_deleted_record_is_never_recreated_by_delayed_renew(camera_env):
    env = camera_env
    await env.e.clock.client.delete(env.key)
    with pytest.raises(ValueError, match="camera_stream_not_live"):
        await retain(env)
    assert not await env.e.clock.client.exists(env.key)


@pytest.mark.anyio
async def test_watch_retry_preserves_a_concurrent_replacement(camera_env, monkeypatch):
    env = camera_env
    original_guard = camera_control.publisher_lease
    calls = 0
    replacement = copy.deepcopy(env.record)
    replacement["start"]["publisher"]["stream_instance_id"] = str(uuid4())

    async def guard(*args):
        nonlocal calls
        lease = await original_guard(*args)
        calls += 1
        if calls == 1:
            await env.e.clock.client.set(
                env.key, json.dumps({"camera_stream": replacement}), ex=7
            )
        return lease

    monkeypatch.setattr(camera_control, "publisher_lease", guard)
    with pytest.raises(ValueError, match="camera_stream_not_live"):
        await retain(env)
    # Retry detects the new START before re-reading the publisher.
    assert calls == 1
    assert await camera_control.record(env.e.lease.sn) == replacement
    assert await env.e.clock.client.ttl(env.key) <= 7


@pytest.mark.anyio
async def test_metadata_refresh_does_not_extend_authority_deadline_or_ttl(camera_env):
    env = camera_env
    active_key = f"l4d:lease:active:{env.e.lease.sn}"
    await env.e.clock.client.pexpire(env.key, 2000)
    active_before = await env.e.clock.client.pttl(active_key)
    clock_before = await env.e.clock.export(env.e.lease)
    await retain(env)
    assert 299 <= await env.e.clock.client.ttl(env.key) <= 300
    assert await env.e.clock.client.pttl(active_key) <= active_before
    clock_after = await env.e.clock.export(env.e.lease)
    assert clock_after.media_clock_id == clock_before.media_clock_id
    assert clock_after.media_lease_expires_at == clock_before.media_lease_expires_at


@pytest.mark.anyio
async def test_refreshed_metadata_survives_its_original_short_expiry(camera_env):
    env = camera_env
    await env.e.clock.client.pexpire(env.key, 1500)
    await keepalive(env)
    await asyncio.sleep(1.6)
    assert await camera_control.record(env.e.lease.sn)
    assert await env.e.clock.client.ttl(env.key) >= 297
    assert await env.e.clock.client.pttl(f"l4d:lease:active:{env.e.lease.sn}") < 59000


@pytest.mark.anyio
async def test_live_renew_is_one_fenced_job(environment, monkeypatch):

    e = environment
    await runtime_tests.enroll(e)
    value, first = await runtime_tests.start(e)
    e.clock.advance(5000)
    before = len(e.sent)
    guard = AsyncMock(side_effect=ValueError("camera_stream_not_live"))
    monkeypatch.setattr(issuer, "retain_live", guard)
    with pytest.raises(ValueError, match="camera_stream_not_live"):
        await e.runtime.submit(runtime_tests.SN, "renew_live", value)
    assert len(e.sent) == before
    guard.side_effect = None
    renew = await e.runtime.submit(runtime_tests.SN, "renew_live", value)
    assert renew["command_seq"] == first["command_seq"] + 1
    assert len(e.sent) == before + 1
    assert e.sent[-1] == renew
    assert not e.store.row.state["outbox"]
    assert guard.await_count == 2


@pytest.mark.anyio
@pytest.mark.parametrize(("shortfall", "delivered"), [(1, True), (2000, False)])
async def test_live_renew_recheck(environment, monkeypatch, shortfall, delivered):
    e = environment
    await runtime_tests.enroll(e)
    value, _ = await runtime_tests.start(e)
    e.clock.advance(5000)
    monkeypatch.setattr(issuer, "retain_live", AsyncMock())
    e.runtime.authority = AsyncMock(side_effect=[60000, 60000 - shortfall])
    before = len(e.sent)
    renew = await e.runtime.submit(
        runtime_tests.SN, "renew_live", {**value, "contract_version": 3}
    )
    assert e.runtime.authority.await_count == 2
    assert e.sent[before:] == ([renew] if delivered else [])
    if delivered:
        assert renew["expires_at_ms"] - renew["issued_at_ms"] <= 60000 - shortfall
        assert issuer.pending_renewal(e.store.row.state) == renew["command_id"]
        await e.runtime.flush(runtime_tests.SN)
        assert e.sent[before:] == [renew]
        await e.runtime.pump(runtime_tests.SN)
        assert e.sent[before:] == [renew]
        assert runtime_tests.SN not in e.runtime.confirmed
    assert not e.store.row.state["outbox"]


def test_live_renew_shares_only_a_pending_identical_tail():
    from datetime import UTC, datetime, timedelta

    from core.camera.runtime_inbox import enqueue
    from core.camera.runtime_state import initial_state

    state = initial_state()
    now = datetime.now(UTC)
    value = {"contract_version": 3, "media_clock_id": str(uuid4())}

    def add(action="renew_live", data=value):
        return enqueue(state, action, data, now, now + timedelta(seconds=5))

    first = add()
    assert add() == first
    add("stop", {})
    second = add()
    assert second != first
    assert add(data={**value, "media_clock_id": str(uuid4())}) != second
    last = add()
    now += timedelta(seconds=6)
    assert add() != last
    assert state["results"][last] == {"error": "camera_job_expired"}


@pytest.mark.anyio
async def test_stop_between_watch_and_exec_cannot_extend_clock(camera_env, monkeypatch):
    env = camera_env
    client = env.e.clock.client
    pipe = type(client.pipeline())
    execute = pipe.execute
    key = f"l4d:lease:{env.e.lease.lease_id}"
    before = await client.hgetall(key)

    async def stop(self, *args, **kwargs):
        if self.watching and any(c[0][0] == "HSET" for c in self.command_stack):
            await client.set(
                env.key,
                json.dumps({"camera_stream": {**env.record, "state": "stopped"}}),
            )
        return await execute(self, *args, **kwargs)

    monkeypatch.setattr(pipe, "execute", stop)
    with pytest.raises(HTTPException) as exc:
        await keepalive(env)
    assert exc.value.status_code == 409
    assert await client.hgetall(key) == before
    env.actor.assert_not_awaited()


@pytest.mark.anyio
async def test_live_receipt_retry_replay_and_rejection(environment, monkeypatch):
    e = environment
    sn = runtime_tests.SN
    await runtime_tests.enroll(e)
    value, _ = await runtime_tests.start(e)
    guard = AsyncMock()
    monkeypatch.setattr(issuer, "retain_live", guard)

    async def renew():
        e.clock.advance(5000)
        return await e.runtime.submit(
            sn, "renew_live", {**value, "contract_version": 3}
        )

    send = e.runtime.send
    e.runtime.send = AsyncMock(side_effect=ConnectionError())
    first = await renew()
    assert e.store.row.state["outbox"][0]["message"] == first
    e.runtime.send = send
    await e.runtime.flush(sn)
    assert e.sent[-1] == first
    second = await renew()
    state = e.store.row.state
    assert first["command_id"] in state["commands"]
    assert second["command_id"] not in state["command_order"] + state["result_order"]
    ack = {k: second[k] for k in ("sn", "command_id", "lease_id", "stream_instance_id")}
    assert not issuer.record_ack(state, {**ack, "result": "started"})
    assert not issuer.record_ack(
        state, {**ack, "result": "renewed", "lease_id": str(uuid4())}
    )
    assert issuer.pending_renewal(state) == second["command_id"]
    assert issuer.record_ack(state, {**ack, "result": "renewed"})
    assert issuer.record_ack(state, {**ack, "result": "renewed"})
    assert not state["outbox"]
    third = await renew()
    state = e.store.row.state
    assert not issuer.record_ack(state, {**ack, "result": "renewed"})
    assert issuer.record_ack(
        state, {**ack, "command_id": third["command_id"], "result": "nack"}
    )
    assert state["active"] is None
    assert third["command_id"] in state["command_order"]


@pytest.mark.anyio
async def test_live_renew_guard_failure_never_commits_a_command(
    environment, monkeypatch
):
    e = environment
    await runtime_tests.enroll(e)
    value, _ = await runtime_tests.start(e)
    e.clock.advance(5000)
    before = copy.deepcopy(e.store.row.state["active"])
    count = len(e.sent)
    monkeypatch.setattr(
        issuer,
        "retain_live",
        AsyncMock(side_effect=ValueError("camera_retention_busy")),
    )
    with pytest.raises(ValueError, match="camera_retention_busy"):
        await e.runtime.submit(
            runtime_tests.SN, "renew_live", {**value, "contract_version": 3}
        )
    assert e.store.row.state["active"] == before
    assert len(e.sent) == count


@pytest.mark.anyio
async def test_redis_outage_cannot_advertise_expired_issuer(monkeypatch):
    from core.camera.changes import alive, heartbeat
    from core.redis_helper import redis_helper
    from redis.exceptions import ConnectionError as RedisConnectionError

    client = AsyncMock()
    client.set.side_effect = client.exists.side_effect = RedisConnectionError()
    monkeypatch.setattr(redis_helper, "get_client", lambda: client)
    await heartbeat("fixture")
    assert not await alive("fixture")


@pytest.mark.anyio
async def test_live_check_expires_and_cannot_recache_after_invalidation(monkeypatch):
    from core.camera.reconciliation import CameraChecks

    check = CameraChecks()
    key = {"sn": "camera", "lease_id": "lease", "stream_instance_id": "first"}
    read = AsyncMock(return_value=20)
    monkeypatch.setattr("core.camera.reconciliation.remaining", read)
    assert await check.valid(12, key, True)
    assert not check.entries
    check.online = True
    assert await check.valid(12, key, True)
    assert await check.valid(12, key, True)
    check.changed(None, 0, "", "13")
    assert await check.valid(12, key, True)
    assert read.await_count == 2
    key["stream_instance_id"] = "second"
    assert await check.valid(12, key, True)
    assert read.await_count == 3
    check.entries[12] = (check.entries[12][0], 0.0)

    async def raced(*_):
        check.changed(None, 0, "", "12")
        return 10

    read.side_effect = raced
    assert await check.valid(12, key, True)
    assert not check.entries
    read.side_effect = None
    read.return_value = 0
    assert not await check.valid(12, key, True)
    check.reset()
    assert not check.online


@pytest.mark.anyio
async def test_retired_stop_skips_job_unless_queued_start(environment, monkeypatch):
    e = environment
    state = e.store.row.state
    assert state["active"] is None and not state["jobs"]

    def queued(*args, **kwargs):
        raise RuntimeError("queued_in_order")

    monkeypatch.setattr(issuer, "enqueue", queued)
    with pytest.raises(ValueError, match="camera_stream_not_live"):
        await e.runtime.submit(runtime_tests.SN, "stop", {})
    e.store.row.state["jobs"].append({"action": "start"})
    with pytest.raises(RuntimeError, match="queued_in_order"):
        await e.runtime.submit(runtime_tests.SN, "stop", {})


@pytest.mark.anyio
async def test_stop_cleanup_only_tolerates_retired_camera(
    camera_env, monkeypatch, caplog
):
    epoch = epoch_of(camera_env.record)
    command = AsyncMock(side_effect=ValueError("camera_stream_not_live"))
    monkeypatch.setattr(issuer.camera_runtime, "command", command)
    send = AsyncMock()
    assert not await camera_control._send_stop(epoch, True, send, cleanup=True)
    send.assert_not_awaited()
    assert "Camera STOP" not in caplog.text
    command.side_effect = None
    send.side_effect = ConnectionError()
    with pytest.raises(ConnectionError):
        await camera_control._send_stop(epoch, True, send)
    assert not await camera_control._send_stop(epoch, True, send, cleanup=True)
    assert "Camera STOP during cleanup failed" in caplog.text
