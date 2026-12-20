"""Coordinator owns the CTL consumer across HTTP replacements."""

from faststream.rabbit.fastapi import RabbitMessage

from core.fs_broker import fs_router
from core.portal_changes import changed, quality_changed
from core.remote_input.mqtt_bridge import handle_device_ctl_message
from core.topologys.declare import q_ctl
from core.topologys.fs_depends import Corr_id_dep, Sn_dep


@fs_router.subscriber(q_ctl)
async def remote_input_ctl(msg: RabbitMessage, sn: Sn_dep, corr_id: Corr_id_dep):
    routing_key = getattr(msg, "routing_key", None) or f"dev.{sn}.ctl"
    data = {}
    accepted = await handle_device_ctl_message(
        routing_key=routing_key,
        payload=msg.body,
        correlation_id=str(corr_id) if corr_id else None,
        metadata=data,
    )
    if accepted:
        kind = data.get("type")
        if kind == "stream_quality_report":
            quality_changed(
                sn,
                data["stream_instance_id"],
                data.get("quality_revision") is not None,
            )
        elif kind in {
            "camera_enrollment_hello",
            "camera_enrollment_proof",
            "camera_readiness_proof",
        }:
            changed(sn, "enrollment")
        elif kind == "stream_state":
            changed(sn, "stream")
