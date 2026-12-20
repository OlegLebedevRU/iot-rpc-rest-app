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
