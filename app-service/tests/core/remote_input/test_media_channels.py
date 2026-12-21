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
