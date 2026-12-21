"""Desktop input through the real Redis registry and an in-memory CTL sender."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from api.internal_v1 import remote_input as api
from core.remote_input.leases import RedisLeaseRegistry
from core.remote_input.pending import PendingCommandRegistry
from core.remote_input.service import RemoteInputService
from fastapi import HTTPException, WebSocketDisconnect


async def desktop():
    leases = RedisLeaseRegistry()
    lease = await leases.acquire(
        1, 1, "desk", "operator", "admin", 60, scope="input", owner_session_id="session"
    )
    lease.stream_mode = "desktop"
    lease.stream_instance_id = uuid4()
    lease.stream_state = "running"
    lease.selected_desktop_id = "screen"
    assert await leases.save_stream(lease, None)
    assert await leases.mark_ws_connected(lease.lease_id)
    return (
        RemoteInputService(leases=leases, pending=PendingCommandRegistry()),
        leases,
        lease,
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "field",
    [
        "scope",
        "owner_session_id",
        "selected_desktop_id",
        "stream_instance_id",
        "ws_owner",
        "expires_at",
        "active",
        "stream_mode",
        "revoked_reason",
    ],
)
async def test_live_binding_checked_on_each_move(monkeypatch, field):
    service, leases, lease = await desktop()
    send = AsyncMock()
    monkeypatch.setattr("core.remote_input.service.send_ctl_command", send)

    async def move():
        return await service.pointer_move(
            lease.lease_id,
            1,
            1,
            1,
            socket_lease=lease,
            caller_user_id="operator",
            caller_session_id="session",
        )

    # Old socket snapshots never override a newly renewed server TTL.
    lease.expires_at = datetime.now(UTC) - timedelta(seconds=10)
    await move()
    if field == "active":
        await leases._client.delete("l4d:lease:active:desk")
    else:
        await leases._client.hset(
            f"l4d:lease:{lease.lease_id}",
            field,
            lease.expires_at.isoformat() if field == "expires_at" else "changed",
        )
    with pytest.raises(HTTPException) as exc:
        await move()
    assert exc.value.status_code == 409
    send.assert_awaited_once()


@pytest.mark.asyncio
async def test_ack_delay_does_not_block_key_up_or_replay_on_disconnect(monkeypatch):
    service, leases, lease = await desktop()
    monkeypatch.setattr(api, "remote_input_service", service)
    assert isinstance(service.pending, PendingCommandRegistry)
    incoming = asyncio.Queue()
    sent = asyncio.Queue()

    async def publish(sn, cmd, ttl):
        await sent.put(cmd.kind)

    async def receive():
        data = await incoming.get()
        if data is None:
            raise WebSocketDisconnect
        return data

    monkeypatch.setattr("core.remote_input.service.send_ctl_command", publish)
    socket = AsyncMock()
    socket.receive_text.side_effect = receive
    async with asyncio.timeout(3):
        session = asyncio.create_task(
            api._serve_input(
                socket, lease, asyncio.Queue(), asyncio.Queue(), asyncio.Queue()
            )
        )
        for kind in ("down", "up"):
            await incoming.put(
                json.dumps({"type": "key_event", "vk": 37, "kind": kind})
            )
        assert await sent.get() == "down"
        assert await sent.get() == "up"
        assert len(service.pending._pending) == 2
        await incoming.put(None)
        await session
        await asyncio.sleep(0)
        assert not service.pending._pending
        await leases.mark_ws_disconnected(lease.lease_id)
        current = await leases.get(lease.lease_id)
        assert (
            current
            and current.scope == "stream"
            and current.stream_instance_id == lease.stream_instance_id
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "event",
    ["mouse_click", "mouse_wheel", "mouse_drag", "shortcut_action", "key_event"],
)
async def test_all_socket_actions_recheck_binding_without_loading_lease(
    monkeypatch, event
):
    service, leases, lease = await desktop()
    monkeypatch.setattr(
        leases, "get", AsyncMock(side_effect=AssertionError("full read"))
    )
    monkeypatch.setattr(service, "check_consumer_compatibility", AsyncMock())
    send = AsyncMock()
    monkeypatch.setattr("core.remote_input.service.send_ctl_command", send)
    await leases._client.hset(f"l4d:lease:{lease.lease_id}", "ws_owner", "new-socket")
    args = {"lease_id": lease.lease_id, "org_id": lease.org_id, "socket_lease": lease}
    with pytest.raises(HTTPException) as exc:
        if event == "mouse_click":
            await service.mouse_click(**args, x=0, y=0)
        elif event == "key_event":
            await service.key_event(**args, kind="down", vk=37)
        elif event == "shortcut_action":
            await service.shortcut_action(**args, action="alt_f4")
        else:
            await service.mouse_action(
                **args, action=event, x=0, y=0, to_x=1, to_y=1, delta=1
            )
    assert exc.value.status_code == 409 and exc.value.detail == "lease inactive"
    send.assert_not_awaited()


@pytest.mark.anyio
async def test_socket_and_rest_share_click_bucket_and_require_matching_source(
    monkeypatch,
):
    from core.config import settings
    from core.remote_input.pending import PendingResult

    service, _, lease = await desktop()
    monkeypatch.setattr(settings.remote_input, "click_rate_per_sec", 1)

    async def ack(sn, cmd, ttl):
        await service.pending.resolve(
            cmd.command_id, PendingResult("injected"), lease.lease_id
        )

    monkeypatch.setattr("core.remote_input.service.send_ctl_command", ack)
    args = {"lease_id": lease.lease_id, "org_id": lease.org_id, "x": 1, "y": 2}
    with pytest.raises(HTTPException) as err:
        await service.mouse_click(**args, desktop_id="screen", source_id="other")
    assert err.value.detail == "desktop_mismatch"
    assert (await service.mouse_click(**args, socket_lease=lease)).result == "injected"
    with pytest.raises(HTTPException) as err:
        await service.mouse_click(**args)
    assert err.value.status_code == 429
