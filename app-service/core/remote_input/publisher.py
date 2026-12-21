from __future__ import annotations

from datetime import timedelta
from typing import Any

from core.config import settings
from core.topologys.declare import topic_publisher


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
    command: Any,
    ttl_ms: int,
) -> None:
    from core.camera.runtime_wire import CameraRuntimeCommand

    if isinstance(command, CameraRuntimeCommand):
        from core.camera.runtime import camera_runtime

        await camera_runtime.release(command)
        return
    exclude = (
        {"raster_step"}
        if command.type == "stream_quality_set" and command.raster_step is None
        else None
    )
    payload = command.model_dump_json(exclude=exclude).encode()
    reliable = getattr(command, "v", 1) == 2
    limit = 32768 if reliable else settings.remote_input.max_command_payload_bytes
    if len(payload) > limit:
        raise ValueError(
            f"Command payload size {len(payload)} bytes exceeds limit of {limit} bytes"
        )

    corr_id = getattr(command, "command_id", getattr(command, "cmd_id", None))
    await publish_ctl(
        sn, payload, corr_id, ttl_ms, reliable=reliable, command_type=command.type
    )


async def publish_ctl(
    sn: str,
    message: bytes | dict,
    correlation: Any,
    ttl_ms: int,
    *,
    reliable: bool,
    command_type: str | None = None,
) -> None:
    """Pass checked bytes through FastStream. Camera runtime supplies a mapping."""
    if type(ttl_ms) is not int or ttl_ms <= 0:
        raise ValueError("invalid_ctl_ttl")
    if isinstance(message, dict):
        command_type = message["type"]
    if not command_type:
        raise ValueError("missing_ctl_type")
    await topic_publisher.publish(
        routing_key=f"{settings.rmq.prefix_srv}.{sn}.{settings.rmq.suffix_control}",
        message=message,
        content_type="application/json",
        correlation_id=correlation,
        persist=reliable,
        expiration=timedelta(milliseconds=ttl_ms),
        headers={
            "correlationData": str(correlation or ""),
            "ctl_type": command_type,
        },
    )
