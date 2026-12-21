"""One publisher per lease and stream epoch, independent of the wire format."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID, uuid4

from fastapi import HTTPException

from core.remote_input import video_models as wire

LIVE = ("starting", "running", "stopping")
RENEWABLE = ("starting", "running")


class DesktopCheckpoint(wire.LeaseRenew):
    receipt: Literal[True] = True


@dataclass(slots=True)
class MediaSession:
    record: dict[str, Any]
    camera: bool
    confirmed_stop: bool = False

    @property
    def start(self) -> dict:
        return self.record["start"]

    @property
    def stream_id(self) -> str:
        return (self.start["publisher"] if self.camera else self.start)[
            "stream_instance_id"
        ]

    @classmethod
    def select(cls, doc: dict, lease: Any) -> MediaSession | None:
        channel = getattr(lease, "media_channel", "exclusive")
        for field, camera in (("camera_stream", True), ("stream", False)):
            record = doc.get(field)
            if not record or record["start"]["lease_id"] != str(lease.lease_id):
                continue
            if (channel == "desktop" and camera) or (
                channel == "camera" and not camera
            ):
                continue
            session = cls(record, camera)
            if (
                session.start.get("sn", lease.sn) != lease.sn
                or session.start.get("publisher", {}).get("sn", lease.sn) != lease.sn
            ):
                continue
            if lease.stream_instance_id is None or session.stream_id == str(
                lease.stream_instance_id
            ):
                return session
        return None

    async def dispatch(
        self, service, lease, send, command, ttl_ms, *, receipt=False, timeout=2.0
    ):
        """Arm desktop replies before publish. Camera receipts are durable at the issuer."""
        from core.camera.runtime_wire import CameraRuntimeCommand

        runtime = isinstance(command, CameraRuntimeCommand)
        pending = None
        if receipt and not self.camera:
            pending = await service.pending.register(
                command_id=UUID(command.command_id),
                lease_id=lease.lease_id,
                sn=lease.sn,
                cmd_type="desktop_checkpoint",
                timeout_sec=timeout,
            )
        try:
            # Monotonic RENEW is delivered by the issuer outbox.
            if not runtime or command.root["type"] != "lease_renew":
                await send(lease.sn, command, ttl_ms=ttl_ms)
            if not receipt:
                return None
            if runtime:
                from core.camera.runtime import camera_runtime

                ack = await camera_runtime.wait_ack(command, timeout)
            elif pending is not None:
                ack = await pending
            else:
                return None
            if str(ack.stream_instance_id) != self.stream_id:
                return None
            return ack
        finally:
            if pending is not None:
                pending.cancel()

    def stop_sender(self, service, lease, send):
        async def publish(sn, command, ttl_ms):
            if (
                sn != lease.sn
                or str(command.lease_id) != str(lease.lease_id)
                or str(command.stream_instance_id) != self.stream_id
            ):
                raise HTTPException(409, "stream_mismatch")
            try:
                ack = await self.dispatch(
                    service, lease, send, command, ttl_ms, receipt=True
                )
            except TimeoutError:
                return
            self.confirmed_stop = bool(ack and ack.result == "stopped")

        return publish

    async def renew(self, service, lease, send, store, ttl_sec, wait_ack, timeout):
        if (
            self.record["state"] not in RENEWABLE
            or str(lease.stream_instance_id) != self.stream_id
        ):
            raise HTTPException(
                409, "camera_stream_not_live" if self.camera else "stream_not_live"
            )
        if self.camera:
            from core.camera.control import epoch_of
            from core.camera.runtime import camera_runtime

            try:
                command = await camera_runtime.command(
                    "renew_live", epoch_of(self.record), lease
                )
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
            deadline = command.expires_at_ms
            ttl_ms = 0
        else:
            now = int(time.time() * 1000)
            deadline = int(lease.expires_at.timestamp() * 1000)
            ttl_ms = min(5000, deadline - now)
            wait_ack = wait_ack and lease.media_channel == "desktop"
            factory = DesktopCheckpoint if wait_ack else wire.LeaseRenew
            command = factory(
                v=2,
                type="lease_renew",
                command_id=str(uuid4()),
                sn=lease.sn,
                lease_id=str(lease.lease_id),
                stream_instance_id=self.stream_id,
                agent_instance_id=self.start["agent_instance_id"],
                descriptor_revision=self.start["descriptor"]["descriptor_revision"],
                issued_at_ms=now,
                expires_at_ms=now + ttl_ms,
                lease_expires_at_ms=deadline,
            )
        try:
            ack = await self.dispatch(
                service, lease, send, command, ttl_ms, receipt=wait_ack, timeout=timeout
            )
        except TimeoutError:
            if not wait_ack:
                raise
            return service._build_lease_response(lease, "terminal_timeout", False)
        if not self.camera:
            await store.retain(lease.sn, self.start, ttl_sec)
        if self.camera or wait_ack:
            current = await service.leases.get(lease.lease_id)
            if (
                current is None
                or current.revoked_reason is not None
                or current.stream_instance_id != lease.stream_instance_id
            ):
                raise HTTPException(404, "lease not found or expired")
        if not wait_ack:
            return service._build_lease_response(lease, renew_status="server_accepted")
        if (
            not ack
            or ack.result != "renewed"
            or (not self.camera and ack.applied_deadline_ms != deadline)
        ):
            return service._build_lease_response(lease, "terminal_nack", False)
        return service._build_lease_response(lease, "terminal_applied", True, deadline)
