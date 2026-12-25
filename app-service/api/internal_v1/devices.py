from core import settings
from core.logging_config import setup_module_logger
from core.models.devices import (
    Device,
    DeviceConnection,
    DeviceGauge,
    DeviceOrgBind,
    DeviceTag,
)
from core.remote_input.leases import lease_registry
from core.schemas.devices import DeviceListResponse, DeviceTagPut
from core.services.devices import DeviceService
from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import select

from api.internal_v1.internal_depends import Internal_Org_dep, Session_dep

log = setup_module_logger(__name__, "api_internal_devices.log")
router = APIRouter(
    prefix=settings.api.internal_v1.devices,
    tags=["Internal Devices"],
    include_in_schema=False,
)


@router.get("/", description="Devices status", response_model=DeviceListResponse)
async def devices(
    session: Session_dep,
    org_id: Internal_Org_dep,
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=100),
    q: str | None = Query(default=None),
    status: str | None = Query(default=None),
    device_id: int | None = Query(default=None),
    sort_by: str = Query(default="device_id"),
    sort_order: str = Query(default="asc"),
):
    return await DeviceService.get_list(
        session=session,
        org_id=org_id,
        device_id=device_id,
        page=page,
        size=size,
        q=q,
        status=status,
        sort_by=sort_by,
        sort_order=sort_order,
    )


@router.put("/{device_id}", description="Add Device tags")
async def add_device_tag(
    session: Session_dep,
    org_id: Internal_Org_dep,
    device_id: int,
    device_tag: DeviceTagPut,
):
    tag_id = await DeviceService.proxy_upsert_tag(
        session, org_id, device_id, device_tag
    )
    return {"tag_id": tag_id}


@router.get("/{device_id}/camera-observation")
async def camera_observation(
    session: Session_dep,
    org_id: Internal_Org_dep,
    device_id: int,
    sn: str = Query(min_length=1),
):
    """Read-only observation. A missing heartbeat or gauge must not hide a camera."""
    query = (
        select(
            DeviceConnection.app_connect,
            DeviceConnection.is_blocked,
            DeviceGauge.gauges,
            DeviceGauge.updated_at,
        )
        .select_from(Device)
        .join(Device.org_bind)
        .join(Device.device_tags)
        .outerjoin(Device.connection)
        .outerjoin(Device.device_gauges.and_(DeviceGauge.type == "84"))
        .where(
            Device.device_id == device_id,
            Device.sn == sn,
            Device.is_deleted.is_(False),
            DeviceOrgBind.org_id == org_id,
            DeviceTag.tag == "camera",
            DeviceTag.value.in_(("openipc", "rpi")),
            DeviceTag.is_deleted.is_(False),
        )
        .limit(1)
    )
    row = (await session.execute(query)).one_or_none() if org_id > 0 else None
    if row is None:
        raise HTTPException(404, "Camera not found")
    online, blocked, gauges, received_at = row
    lease = await lease_registry.get_active(sn)
    return {
        "device_id": device_id,
        "sn": sn,
        "org_id": org_id,
        "terminal_online": online is True and not blocked,
        "lease_active": lease is not None and lease.is_active(),
        "items": (
            [
                {
                    "device_id": device_id,
                    "type": "84",
                    "gauges": gauges,
                    "updated_at": received_at,
                }
            ]
            if gauges is not None
            else []
        ),
    }
