from typing import Any

import pytest
from core.remote_input.leases import LeaseRegistry, _dict_to_lease, _lease_to_dict


@pytest.mark.anyio
@pytest.mark.parametrize("first,second", [("camera", "desktop"), ("desktop", "camera")])
async def test_two_view_only_channels_one_owner(first, second):
    from core.remote_input.leases import LeaseConflictError

    registry = LeaseRegistry()
    owner: dict[str, Any] = {
        "org_id": 1,
        "device_id": 42,
        "sn": "DUAL",
        "owner_user_id": "a",
        "owner_role": "3",
        "ttl_sec": 60,
        "scope": "stream",
        "owner_session_id": "browser",
    }
    a = await registry.acquire(**owner, media_channel=first)
    for wrong in (
        {"owner_user_id": "b"},
        {"owner_session_id": "different"},
        {"org_id": 2},
        {"device_id": 43},
        {"scope": "input"},
    ):
        with pytest.raises(LeaseConflictError):
            invalid: dict[str, Any] = {**owner, **wrong}
            await registry.acquire(**invalid, media_channel=second)
    b = await registry.acquire(**owner, media_channel=second)
    assert a.lease_id != b.lease_id
    assert (await registry.acquire(**owner, media_channel=first)).lease_id == a.lease_id
    for lease in (a, b):
        assert _dict_to_lease(_lease_to_dict(lease)).slot == lease.slot
        with pytest.raises(LeaseConflictError):
            await registry.upgrade_scope(lease.lease_id, "input")
    with pytest.raises(LeaseConflictError):
        await registry.acquire(**owner)
    await registry.revoke(a.lease_id)
    assert await registry.get_active("DUAL", first) is None
    assert await registry.get_active("DUAL", second) is b
    assert await registry.touch(b.lease_id, 60)


@pytest.mark.anyio
@pytest.mark.parametrize("reply", ["valid", "stale", "missing"])
async def test_desktop_checkpoint_only_accepts_current_deadline(monkeypatch, reply):
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from core.remote_input import service
    from core.remote_input.mqtt_bridge import handle_device_ctl_message
    from core.remote_input.pending import PendingCommandRegistry

    registry = LeaseRegistry()
    pending = PendingCommandRegistry()
    srv = service.RemoteInputService(leases=registry, pending=pending)
    lease = await registry.acquire(
        sn="DUAL",
        device_id=42,
        org_id=1,
        owner_user_id="a",
        owner_role="3",
        owner_session_id="browser",
        scope="stream",
        ttl_sec=60,
        media_channel="desktop",
    )
    lease.stream_instance_id = uuid4()
    lease.camera_scoped = False
    start = {
        "lease_id": str(lease.lease_id),
        "stream_instance_id": str(lease.stream_instance_id),
        "agent_instance_id": str(uuid4()),
        "descriptor": {"descriptor_revision": str(uuid4())},
    }
    store = service.video_control.store
    monkeypatch.setattr(
        store,
        "get",
        AsyncMock(return_value={"stream": {"state": "running", "start": start}}),
    )
    monkeypatch.setattr(store, "retain", AsyncMock())
    sent = []

    async def send(sn, cmd, ttl_ms):
        sent.append(cmd.model_dump(mode="json"))
        if "receipt" not in sent[-1] or reply == "missing":
            return
        ack = {
            "v": 1,
            "type": "ack",
            "code": "media_channels_v1",
            "result": "renewed",
            "sn": sn,
            "command_id": cmd.command_id,
            "lease_id": cmd.lease_id,
            "stream_instance_id": cmd.stream_instance_id,
            "applied_deadline_ms": cmd.lease_expires_at_ms - int(reply == "stale"),
        }

        async def deliver(payload, key):
            return await handle_device_ctl_message(
                routing_key=f"dev.{sn}.ctl",
                payload=payload,
                correlation_id=key,
                cmd_registry=pending,
            )

        assert not await deliver(ack, str(uuid4()))
        assert not await deliver(dict(ack, lease_id=str(uuid4())), cmd.command_id)
        assert await deliver(ack, cmd.command_id)

    monkeypatch.setattr(service, "send_ctl_command", send)
    snapshot = {}
    assert (
        await srv.keepalive_lease(lease.lease_id, snapshot=snapshot)
    ).terminal_healthy is None
    assert snapshot["stream"]["start"] == start
    store.get.assert_awaited_once_with(lease.sn)
    assert "receipt" not in sent[-1]
    result = await srv.keepalive_lease(lease.lease_id, wait_ack=True, timeout_sec=0.15)
    assert sent[-1]["receipt"] is True
    assert result.terminal_healthy is (reply == "valid")
    assert not pending._pending


@pytest.mark.anyio
@pytest.mark.parametrize("reply", ["stopped", "renewed", "other_stream", "timeout"])
async def test_stop_requires_exact_receipt_before_confirmation(reply):
    from types import SimpleNamespace
    from uuid import uuid4

    from core.remote_input.media_session import MediaSession
    from core.remote_input.pending import PendingCommandRegistry
    from core.remote_input.schemas import CtlAck

    lease = SimpleNamespace(
        sn="DUAL", lease_id=uuid4(), stream_instance_id=uuid4(), media_channel="desktop"
    )
    command = SimpleNamespace(
        lease_id=str(lease.lease_id),
        stream_instance_id=str(lease.stream_instance_id),
        command_id=str(uuid4()),
    )
    start = {
        "lease_id": command.lease_id,
        "stream_instance_id": command.stream_instance_id,
    }
    doc = {
        "camera_stream": {"start": {"lease_id": str(uuid4())}},
        "stream": {"start": start},
    }
    session = MediaSession.select(doc, lease)
    assert session and not session.camera
    service = SimpleNamespace(pending=PendingCommandRegistry())

    async def send(sn, cmd, ttl_ms):
        if reply == "timeout":
            raise TimeoutError
        ack = CtlAck.model_validate(
            {
                "v": 1,
                "type": "ack",
                "sn": sn,
                "command_id": cmd.command_id,
                "lease_id": cmd.lease_id,
                "stream_instance_id": uuid4()
                if reply == "other_stream"
                else cmd.stream_instance_id,
                "code": "media_channels_v1",
                "result": "renewed" if reply == "renewed" else "stopped",
            }
        )
        assert await service.pending.reply(ack)

    await session.stop_sender(service, lease, send)(lease.sn, command, 5000)
    assert session.confirmed_stop is (reply == "stopped")
    lease.stream_instance_id = uuid4()
    assert MediaSession.select(doc, lease) is None
