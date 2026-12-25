"""Integrated camera attachment, independent of external switch discovery."""

import re
from uuid import UUID

from sqlalchemy import select

from core.models.devices import DeviceTag


def validate_csi(camera: dict) -> dict:
    item = camera.get("csi")
    boot = camera.get("enrollment_wake_v1")
    if (
        set(camera)
        != {"camera_id", "camera_contract_revision", "csi", "enrollment_wake_v1"}
        or camera["camera_id"] != "cam:ip000001"
        or camera["camera_contract_revision"] != "siplite-camera/1.0.0"
        or not isinstance(boot, str)
        or str(UUID(boot)) != boot
        or UUID(boot).version != 4
        or not isinstance(item, dict)
        or set(item) != {"board_mac", "sensor", "generation"}
        or item["sensor"] != "imx708"
        or type(item["generation"]) is not int
        or not 1 <= item["generation"] <= 2147483647
        or not isinstance(item["board_mac"], str)
        or not re.fullmatch(r"[0-9a-f][02468ace](?::[0-9a-f]{2}){5}", item["board_mac"])
        or item["board_mac"] == "00:00:00:00:00:00"
    ):
        raise ValueError("invalid_csi_attachment")
    return item


async def assigned(session, device_id: int) -> bool:
    tags = await session.scalars(
        select(DeviceTag.value).where(
            DeviceTag.device_id == device_id,
            DeviceTag.is_deleted.is_(False),
            DeviceTag.tag == "camera",
        )
    )
    return set(tags) == {"rpi"}
