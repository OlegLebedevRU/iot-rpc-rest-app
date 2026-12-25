"""Post-commit invalidation for background camera reconciliation only."""

import asyncio
import logging
import time

from sqlalchemy import select

from core.camera.csi import assigned
from core.camera.native_contract import MEDIA11, modern_selection
from core.camera.projection import _NATIVE, observed_camera
from core.camera.runtime_admission import configuration
from core.camera.runtime_store import combine, project
from core.models import db_helper
from core.models.camera_authority import CameraAuthority
from core.models.devices import Device, DeviceConnection, DeviceGauge

log = logging.getLogger(__name__)
CHANNEL = "camera_admission_changed"


async def remaining(session, device_id: int, identity: dict, running: bool) -> float:
    """One consistent snapshot of device identity, admission, presence and gauge 84."""
    row = (
        await session.execute(
            select(CameraAuthority.state, CameraAuthority.issuer_context, DeviceGauge)
            .select_from(CameraAuthority)
            .join(Device, Device.sn == CameraAuthority.sn)
            .join(DeviceConnection, DeviceConnection.device_id == Device.device_id)
            .join(DeviceGauge, DeviceGauge.device_id == Device.device_id)
            .where(
                CameraAuthority.sn == identity["sn"],
                Device.device_id == device_id,
                Device.is_deleted.is_(False),
                DeviceConnection.app_connect.is_(True),
                DeviceConnection.is_blocked.is_(False),
                DeviceGauge.type == "84",
                DeviceGauge.is_deleted.is_(False),
            )
        )
    ).one_or_none()
    if row is None:
        return 0
    raw, context, gauge = row
    durable = project(combine(raw, context))
    active = durable["active"]
    if active is None:
        if running or durable["ready"] is None:
            return 0
    elif any(
        active["start"][key] != identity[key]
        for key in ("lease_id", "stream_instance_id")
    ):
        return 0
    configured = durable["configured"]
    if not configured:
        return 0
    selection = configured.get("selection")
    native = selection is not None
    revision = selection["camera_contract_revision"] if native else MEDIA11
    camera, observation, seconds = observed_camera(
        gauge,
        _NATIVE[revision][0],
        native,
        3 if native and modern_selection(selection) else 2,
    )
    if camera and "csi" in camera and not await assigned(session, device_id):
        return 0
    if seconds <= 0 or camera is None:
        return 0
    try:
        actual = configuration(
            camera,
            configured["descriptor"],
            configured["binding"]["physical_camera_mac"],
            observation=observation,
            selection=selection,
        )
    except ValueError, TypeError:
        return 0
    return seconds if actual == configured else 0


class CameraChecks:
    """Keep only stream identities and deadlines, never grants or credentials."""

    def __init__(self):
        self.online = False
        self.entries: dict[int, tuple[tuple, float]] = {}
        self.interest = asyncio.Event()

    def changed(self, _conn, _pid, _channel, payload: str):
        if payload.isdecimal() and len(payload) <= 10:
            self.entries.pop(int(payload), None)
        else:
            self.entries.clear()

    def reset(self, *_):
        self.online = False
        self.entries.clear()

    async def valid(self, device_id: int, identity: dict, running: bool) -> bool:
        key = tuple(identity[k] for k in ("sn", "lease_id", "stream_instance_id"))
        now = time.monotonic()
        if running:
            self.interest.set()
        item = self.entries.get(device_id)
        if running and self.online and item and item[0] == key and now < item[1]:
            return True
        # A concurrent notification removes this token even during the SELECT.
        marker = (key, 0.0)
        if self.online and running:
            self.entries[device_id] = marker
        async with db_helper.session_factory() as session:
            seconds = await remaining(session, device_id, identity, running)
        if self.entries.get(device_id) is marker:
            if seconds > 0:
                self.entries[device_id] = (key, now + min(30, seconds))
            else:
                self.entries.pop(device_id, None)
        return seconds > 0

    async def listen(self):
        # Borrow one coordinator connection only while cameras are active.
        # A single-slot pool must keep its slot for actual work.
        if getattr(db_helper.engine.sync_engine.pool, "size", lambda: 0)() < 2:
            return
        while True:
            await self.interest.wait()
            self.interest.clear()
            try:
                async with db_helper.engine.connect() as db:
                    conn = (await db.get_raw_connection()).driver_connection
                    if conn is None:
                        raise ConnectionError("camera_listener_unavailable")
                    await conn.add_listener(CHANNEL, self.changed)
                    conn.add_termination_listener(self.reset)
                    try:
                        while await conn.fetchval(
                            """SELECT EXISTS(SELECT FROM pg_listening_channels() ch WHERE ch=$1)
                                  AND count(*)=4 FROM pg_trigger
                                WHERE tgname=$1 AND tgenabled IN ('O','A')
                                  AND tgrelid IN (to_regclass('tb_device_gauges'),
                                      to_regclass('tb_device_connections'), to_regclass('tb_devices'),
                                      to_regclass('tb_camera_authorities'))""",
                            CHANNEL,
                            timeout=2,
                        ):
                            self.online = True
                            await asyncio.sleep(10)
                            if not self.interest.is_set():
                                break
                            self.interest.clear()
                            now = time.monotonic()
                            self.entries = {
                                k: v for k, v in self.entries.items() if v[1] > now
                            }
                        else:
                            raise ConnectionError(
                                "camera_triggers_or_subscription_unavailable"
                            )
                    finally:
                        self.reset()
                        if not conn.is_closed():
                            conn.remove_termination_listener(self.reset)
                            await conn.remove_listener(CHANNEL, self.changed)
            except Exception:
                self.reset()
                log.warning(
                    "Camera notifications unavailable, using direct checks",
                    exc_info=True,
                )
                await asyncio.sleep(2)


checks = CameraChecks()
