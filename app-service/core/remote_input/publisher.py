from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

from core.config import settings
from core.remote_input.schemas import (
    CtlLeaseRenew,
    InventoryGetCommand,
    KeyEventCommand,
    MouseClickCommand,
    PointerMoveCommand,
    ShortcutActionCommand,
    StreamStartCommand,
    StreamStopCommand,
)
from core.topologys.declare import topic_publisher

CtlCommand = (
    PointerMoveCommand
    | MouseClickCommand
    | ShortcutActionCommand
    | InventoryGetCommand
    | StreamStartCommand
    | StreamStopCommand
    | KeyEventCommand
    | CtlLeaseRenew
    | Any
)


class DefaultControlPublisher:
    async def publish_control_command(
        self,
        sn: str,
        cmd: Any,
        ttl_ms: int | None = None,
    ) -> None:
        if ttl_ms is None:
            ttl_sec = getattr(cmd, "ttl_sec", 60)
            ttl_ms = int(ttl_sec * 1000)
        await send_ctl_command(sn, cmd, ttl_ms=ttl_ms)


default_control_publisher = DefaultControlPublisher()


async def send_ctl_command(
    sn: str,
    command: CtlCommand,
    ttl_ms: int,
) -> None:
    from core.camera.runtime_wire import CameraRuntimeCommand

    if isinstance(command, CameraRuntimeCommand):
        from core.camera.runtime import camera_runtime

        await camera_runtime.release(command)
        return
    message_dict = command.model_dump(mode="json")
    if command.type == "stream_quality_set" and message_dict.get("raster_step") is None:
        message_dict.pop("raster_step", None)
    payload_json = json.dumps(message_dict, ensure_ascii=False).encode("utf-8")
    payload_len = len(payload_json)

    limit = (
        32768
        if getattr(command, "v", 1) == 2
        else settings.remote_input.max_command_payload_bytes
    )
    if payload_len > limit:
        raise ValueError(
            f"Command payload size {payload_len} bytes exceeds limit of "
            f"{settings.remote_input.max_command_payload_bytes} bytes"
        )

    corr_id = getattr(command, "command_id", getattr(command, "cmd_id", None))
    await publish_ctl(
        sn, message_dict, corr_id, ttl_ms, reliable=message_dict.get("v") == 2
    )


async def publish_ctl(
    sn: str, message: dict, correlation: Any, ttl_ms: int, *, reliable: bool
) -> None:
    """AMQP persistence selects MQTT QoS 1. Numeric aio-pika TTLs are seconds."""
    if type(ttl_ms) is not int or ttl_ms <= 0:
        raise ValueError("invalid_ctl_ttl")
    await topic_publisher.publish(
        routing_key=f"{settings.rmq.prefix_srv}.{sn}.{settings.rmq.suffix_control}",
        message=message,
        correlation_id=correlation,
        persist=reliable,
        expiration=timedelta(milliseconds=ttl_ms),
        headers={
            "correlationData": str(correlation or ""),
            "ctl_type": message["type"],
        },
    )
