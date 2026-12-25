"""Negotiated HTTP reader for native camera state, independent of MFT inventory."""

import copy
import json
from collections.abc import Callable
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, model_validator
from sqlalchemy import select

from core.camera.admission import camera_from_gauge, validate_gauge
from core.camera.contract import REVISION
from core.camera.csi import assigned
from core.camera.native_contract import (
    CAPABILITIES,
    CAPABILITIES3,
    CAPABILITIES4,
    CAPABILITIES5,
    MEDIA3,
    MEDIA11,
    MEDIA12,
    MEDIA13,
    MEDIA14,
    validate11,
    validate12,
    validate13,
    validate14,
)
from core.camera.start_policy import start_enabled
from core.config import settings
from core.models.devices import DeviceConnection, DeviceGauge


class _CameraView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    negotiated_v2: Literal[False] = False
    video_capabilities: None = None
    camera: dict[str, Any] | None
    main_app_online: bool
    fresh: bool
    producer_adapter: dict[str, Any]


class CameraCapabilityView(_CameraView):
    camera_contract_revision: Literal["siplite-camera/1.0.0"] = REVISION


class _NativeView(_CameraView):
    check: ClassVar[Callable[[str, dict], dict]]
    camera_observation: dict[str, Any] | None
    camera_capabilities: dict[str, Any]

    @model_validator(mode="after")
    def validate_native(self):
        check = type(self).check
        check("camera_capabilities", self.camera_capabilities)
        if self.camera_observation is not None:
            check("camera_observation", self.camera_observation)
            if (
                self.camera is None
                or self.camera_observation["source_id"] != self.camera["camera_id"]
            ):
                raise ValueError("camera_observation_source_mismatch")
        return self


class CameraCapabilityView11(_NativeView):
    camera_contract_revision: Literal["siplite-camera/1.1.0"] = MEDIA11
    check = staticmethod(validate11)


class _Media3View(_NativeView):
    contract_version: Literal[3] = 3
    media_contract_revision: Literal["l4-media/3.0.0"] = MEDIA3


class CameraCapabilityView12(_Media3View):
    camera_contract_revision: Literal["siplite-camera/1.2.0"] = MEDIA12
    check = staticmethod(validate12)


class CameraCapabilityView13(_Media3View):
    camera_contract_revision: Literal["siplite-camera/1.3.0"] = MEDIA13
    check = staticmethod(validate13)


class CameraCapabilityView14(_Media3View):
    camera_contract_revision: Literal["siplite-camera/1.4.0"] = MEDIA14
    check = staticmethod(validate14)


_NATIVE = {
    MEDIA11: (CameraCapabilityView11, CAPABILITIES),
    MEDIA12: (CameraCapabilityView12, CAPABILITIES3),
    MEDIA13: (CameraCapabilityView13, CAPABILITIES4),
    MEDIA14: (CameraCapabilityView14, CAPABILITIES5),
}


@lru_cache(maxsize=32)
def _checked_gauge(raw: str) -> None:
    # Cache only successful validation of the exact JSONB snapshot. Access,
    # server receipt time and device status are checked on every read.
    validate_gauge(json.loads(raw))


def observed_camera(gauge, native_view, native: bool, media_version: int):
    camera = None
    observation = None
    remaining = 0.0
    if gauge is not None:
        try:
            snapshot = json.dumps(
                gauge.gauges, ensure_ascii=False, allow_nan=False, separators=(",", ":")
            )
            if len(snapshot) > 32768:
                raise ValueError("invalid_camera_json_bounds")
            _checked_gauge(snapshot)
            observed = camera_from_gauge(gauge.gauges, "cam:ip000001")
            if observed and observed.get("camera_contract_revision") == REVISION:
                camera = copy.deepcopy(observed)
            matches = [
                item
                for record in gauge.gauges.get("300", [])
                for item in record.get("450", {}).get("media_observations", [])
                if item["source_id"] == "cam:ip000001"
            ]
            if native and len(matches) == 1:
                observation = native_view.check("camera_observation", matches[0])
                if camera and "csi" not in camera:
                    camera["actual_track"] = None
            updated = gauge.updated_at
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=UTC)
            age = (datetime.now(UTC) - updated).total_seconds()
            if (
                camera is not None
                and (not native or observation is not None)
                and age >= 0
            ):
                remaining = (30 if media_version == 3 else 60) - age
        except ValueError, TypeError, AttributeError, KeyError:
            camera = None
            observation = None
    return camera, observation, remaining


async def camera_capability(
    session,
    device_id: int,
    *,
    authorized_sn: str | None = None,
    native: bool = False,
    media_version: int = 2,
    camera_revision: str | None = None,
) -> (
    CameraCapabilityView
    | CameraCapabilityView11
    | CameraCapabilityView12
    | CameraCapabilityView13
    | CameraCapabilityView14
):
    if (
        camera_revision not in (None, MEDIA11, MEDIA12, MEDIA13, MEDIA14)
        or camera_revision in (MEDIA13, MEDIA14)
        and (not native or media_version != 3)
    ):
        raise ValueError("unsupported_camera_projection_selection")
    revision = camera_revision
    if revision not in (MEDIA13, MEDIA14):
        revision = MEDIA12 if media_version == 3 else MEDIA11
    native_view, capabilities = _NATIVE[revision]
    connection = await session.scalar(
        select(DeviceConnection).where(DeviceConnection.device_id == device_id)
    )
    online = bool(
        connection and connection.app_connect is True and not connection.is_blocked
    )
    gauge = await session.scalar(
        select(DeviceGauge).where(
            DeviceGauge.device_id == device_id,
            DeviceGauge.type == "84",
            DeviceGauge.is_deleted.is_(False),
        )
    )
    camera, observation, remaining = observed_camera(
        gauge, native_view, native, media_version
    )
    if (
        camera
        and "csi" in camera
        and (
            not native or revision != MEDIA14 or not await assigned(session, device_id)
        )
    ):
        camera, observation, remaining = None, None, 0
    fresh = remaining > 0
    source = observation if native else camera
    actual_track = source.get("actual_track") if source else None
    reason = (
        "camera_main_app_offline"
        if not online
        else (
            "camera_capabilities_stale"
            if not fresh
            else (
                "camera_actual_track_unknown"
                if actual_track is None
                else (
                    "camera_writers_disabled"
                    if not start_enabled(authorized_sn)
                    else None
                )
            )
        )
    )
    if native and reason is None and not settings.camera.monotonic_runtime_enabled:
        reason = "camera_monotonic_runtime_disabled"
    if native and reason is None and not settings.camera.native_auto_enabled:
        reason = "camera_native_auto_disabled"
    view_type = native_view if native else CameraCapabilityView
    extra = {}
    if native:
        extra = {
            "camera_observation": observation,
            "camera_capabilities": copy.deepcopy(capabilities),
        }
    return view_type(
        **extra,
        camera=camera,
        main_app_online=online,
        fresh=fresh,
        producer_adapter={
            "ready": reason is None,
            "reason": reason,
            "source_type": "camera",
            "source_id": "cam:ip000001",
            "control_version": 1,
            "control_mode": "usb-camera",
            "recovery_policy": "stop_on_failure",
        },
    )
