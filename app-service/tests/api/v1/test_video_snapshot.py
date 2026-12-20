"""Optional status enrichment must not weaken video-state authorization."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import api.internal_v1.remote_input as api
import pytest
from core.remote_input.schemas import AgentStatusView, LeaseStatusView, StatusResponse
from fastapi import HTTPException, Request


@pytest.mark.anyio
async def test_combined_status_enforces_owner_and_distinguishes_absent_stream(
    monkeypatch,
):
    snapshot = StatusResponse(
        sn="device",
        agent=AgentStatusView(online=True, desktop_available=True, stale=False),
        lease=LeaseStatusView(active=True, lease_id=uuid4(), scope="stream"),
    )
    monkeypatch.setattr(
        api.remote_input_service, "get_status", AsyncMock(return_value=snapshot)
    )
    owner = AsyncMock(side_effect=HTTPException(403))
    monkeypatch.setattr(api, "_state_owner", owner)
    read = AsyncMock(side_effect=HTTPException(404, "video_state_not_found"))
    monkeypatch.setattr(api, "_read_video_state", read)
    request = Request({"type": "http", "headers": []})

    async def status(include=True):
        return await api.get_device_status(
            "device", 1, AsyncMock(), AsyncMock(), request, include
        )

    assert await status(False) is snapshot
    owner.assert_not_awaited()
    with pytest.raises(HTTPException) as denied:
        await status()
    assert denied.value.status_code == 403
    read.assert_not_awaited()
    owner.side_effect = None
    owner.return_value = SimpleNamespace(sn="other")
    with pytest.raises(HTTPException) as mismatch:
        await status()
    assert mismatch.value.status_code == 409
    read.assert_not_awaited()
    owner.return_value.sn = snapshot.sn
    assert (await status()).model_dump() == dict(
        snapshot.model_dump(), video_state=None
    )
    read.side_effect = HTTPException(422, "camera_contract_not_negotiated")
    with pytest.raises(HTTPException) as refused:
        await status()
    assert refused.value.status_code == 422
    snapshot.lease.scope = "view"
    assert await status() is snapshot
    assert read.await_count == 2


@pytest.mark.anyio
async def test_camera_lease_uses_exact_owner_and_explicit_empty_state(monkeypatch):
    from datetime import UTC, datetime

    lease_id = uuid4()
    request = Request(
        {
            "type": "http",
            "headers": [
                (b"x-l4-camera-contract", api.MEDIA14.encode()),
                (b"x-user-id", b"owner"),
                (b"x-session-id", b"viewer"),
            ],
        }
    )
    monkeypatch.setattr(api, "require_camera_runtime_headers", lambda request: True)
    auth = AsyncMock(return_value=SimpleNamespace(lease_id=lease_id))
    monkeypatch.setattr(api.video_control, "authorize", auth)
    lease = api.CameraLeaseView12(
        sn="device",
        lease_id=str(lease_id),
        scope="stream",
        active=True,
        expires_at=datetime.now(UTC),
        owner_user_id="owner",
        owner_session_id="viewer",
        media_lease_expires_at=9000,
        media_remaining_ms=7000,
        media_clock_id=uuid4(),
    )
    monkeypatch.setattr(api, "_camera_lease", AsyncMock(return_value=lease))
    read = AsyncMock(side_effect=HTTPException(404, "video_state_not_found"))
    monkeypatch.setattr(api, "_read_video_state", read)

    async def get(include):
        return await api.get_video_lease(lease_id, 1, AsyncMock(), request, include)

    assert await get(False) is lease
    read.assert_not_awaited()
    assert (await get(True)).model_dump() == dict(lease.model_dump(), video_state=None)
    read.assert_awaited_once_with(auth.return_value, request)
    assert auth.await_args is not None
    assert auth.await_args.args[3:] == ("owner", "viewer")
    read.side_effect = HTTPException(422, "camera_contract_not_negotiated")
    with pytest.raises(HTTPException) as exc:
        await get(True)
    assert exc.value.status_code == 422
    auth.side_effect = HTTPException(403)
    with pytest.raises(HTTPException) as denied:
        await get(True)
    assert denied.value.status_code == 403
    assert read.await_count == 2


@pytest.mark.anyio
async def test_quality_reads_one_document_after_authorization(monkeypatch):
    read = AsyncMock(return_value={})
    monkeypatch.setattr(api.video_control.store, "get", read)
    access = AsyncMock(side_effect=[None, 42])
    monkeypatch.setattr(api.DeviceRepo, "get_device_id", access)
    stream = uuid4()
    with pytest.raises(HTTPException) as denied:
        await api.get_video_quality("device", stream, 1, AsyncMock(), AsyncMock())
    assert denied.value.status_code == 403
    read.assert_not_awaited()
    result = await api.get_video_quality("device", stream, 1, AsyncMock(), AsyncMock())
    assert result == {"available": False}
    read.assert_awaited_once_with("device")
