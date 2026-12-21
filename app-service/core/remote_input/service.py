from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import settings
from core.crud.device_repo import DeviceRepo
from core.logging_config import setup_module_logger
from core.remote_input import video_models as video_wire
from core.remote_input.leases import (
    Lease,
    LeaseConflictError,
    LeaseRegistryProtocol,
    lease_registry,
    mask_user_id,
)
from core.remote_input.pending import (
    PendingCommandRegistryProtocol,
    PendingResult,
    pending_registry,
)
from core.remote_input.presence import (
    PresenceRegistryProtocol,
    presence_registry,
)
from core.remote_input.publisher import (
    default_control_publisher,
    send_ctl_command,
)
from core.remote_input.rate_limit import RateLimiter, rate_limiter
from core.remote_input.schemas import (
    ALLOWED_VK_CODES,
    ClickResult,
    CtlLeaseRenew,
    InventoryGetCommand,
    InventoryInfo,
    KeyEventCommand,
    KeyResult,
    LeaseResponse,
    LeaseScope,
    LeaseStatusView,
    MouseClickCommand,
    MouseDragCommand,
    MouseWheelCommand,
    PointerMoveCommand,
    ShortcutActionCommand,
    ShortcutActionType,
    ShortcutResult,
    StatusResponse,
    StreamStartCommand,
    StreamStartResponse,
    StreamStopCommand,
    StreamStopResponse,
)
from core.remote_input.video_control import video_control

log = setup_module_logger(__name__, "remote_input.log")


def _parse_semver(v: str | None) -> tuple[int, ...]:
    if not v:
        return (0, 0, 0)
    parts: list[int] = []
    for part in v.strip().split("."):
        digits = "".join(filter(str.isdigit, part))
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def log_audit(
    event: str,
    *,
    lease_id: UUID | None = None,
    org_id: int | None = None,
    device_id: int | None = None,
    sn: str | None = None,
    cmd_type: str | None = None,
    result: str | None = None,
    code: str | None = None,
    latency_ms: int | None = None,
    owner_user_id: str | None = None,
    channel: str | None = None,
    reason: str | None = None,
    request_id: str | None = None,
    command_id: str | None = None,
    renew_status: str | None = None,
    **kwargs: Any,
) -> None:
    data: dict[str, Any] = {
        "event": event,
        "ts": time.time(),
        "lease_id": str(lease_id) if lease_id else None,
        "org_id": org_id,
        "device_id": device_id,
        "sn": sn,
        "type": cmd_type,
        "result": result,
        "code": code,
        "latency_ms": latency_ms,
        "owner_user_id": owner_user_id,
        "channel": channel,
        "reason": reason,
        "request_id": request_id,
        "command_id": command_id,
        "renew_status": renew_status,
        **kwargs,
    }
    log.info("AUDIT: %s", json.dumps(data, ensure_ascii=False))


def _delivery_status(result: str) -> Literal["injected", "nack", "unconfirmed"]:
    if result == "injected":
        return "injected"
    return "nack" if result == "nack" else "unconfirmed"


class DesktopCheckpoint(video_wire.LeaseRenew):
    """Only negotiated media_channels_v1 agents receive this extension."""

    receipt: Literal[True] = True


class RemoteInputService:
    def __init__(
        self,
        leases: LeaseRegistryProtocol = lease_registry,
        presence: PresenceRegistryProtocol = presence_registry,
        pending: PendingCommandRegistryProtocol = pending_registry,
        limiter: RateLimiter = rate_limiter,
        publisher: Any = None,
    ) -> None:
        self.leases = leases
        self.presence = presence
        self.pending = pending
        self.limiter = limiter
        self.publisher = publisher or default_control_publisher

    def _build_lease_response(
        self,
        lease: Lease,
        renew_status: str | None = None,
        terminal_healthy: bool | None = None,
        applied_deadline_ms: int | None = None,
    ) -> LeaseResponse:
        ws_path = f"/api/internal/v1/remote-input/ws/lease/{lease.lease_id}"
        return LeaseResponse(
            lease_id=lease.lease_id,
            sn=lease.sn,
            device_id=lease.device_id,
            org_id=lease.org_id,
            owner_user_id=lease.owner_user_id,
            owner_role=lease.owner_role,
            scope=lease.scope,
            owner_session_id=lease.owner_session_id,
            created_at=lease.created_at,
            expires_at=lease.expires_at,
            keepalive_sec=settings.remote_input.lease_keepalive_sec,
            ws_path=ws_path,
            stream_instance_id=lease.stream_instance_id,
            selected_desktop_id=lease.selected_desktop_id,
            selected_session_id=lease.selected_session_id,
            stream_mode=lease.stream_mode,
            stream_state=lease.stream_state,
            renew_status=renew_status,
            terminal_healthy=terminal_healthy,
            applied_deadline_ms=applied_deadline_ms,
        )

    def _validate_role_and_scope(
        self,
        norm_role: str,
        scope: LeaseScope,
        is_superuser: bool = False,
    ) -> None:
        actual_superuser = norm_role in ("superuser", "root") or (
            is_superuser and norm_role == "superuser"
        )

        if scope == "files":
            raise HTTPException(status_code=403, detail="use_file_manager_control")

        if scope == "console":
            if not actual_superuser and norm_role != "l4desk_owner":
                raise HTTPException(status_code=403, detail="scope_not_allowed")
            return

        if norm_role in ("viewer", "4"):
            if scope != "view":
                raise HTTPException(status_code=403, detail="scope_not_allowed")
            return

        if norm_role in ("admin", "user", "l4desk_owner"):
            if scope not in ("view", "stream", "input"):
                raise HTTPException(status_code=403, detail="scope_not_allowed")
            return

        if actual_superuser:
            return

        raise HTTPException(status_code=403, detail="scope_not_allowed")

    async def acquire_lease(
        self,
        session: AsyncSession,
        sn: str,
        org_id: int,
        owner_user_id: str,
        owner_role: str,
        scope: LeaseScope = "input",
        owner_session_id: str = "",
        ttl_sec: int | None = None,
        is_superuser: bool = False,
        channel: str | None = None,
    ) -> LeaseResponse:
        norm_role = str(owner_role).strip().lower()
        self._validate_role_and_scope(norm_role, scope, is_superuser=is_superuser)

        device_id = await DeviceRepo.get_device_id(
            session, sn=sn, org_id=org_id, lock_binding=True
        )
        if device_id is None:
            raise HTTPException(
                status_code=403,
                detail="device not available for organization",
            )

        if scope == "view":
            agent_view = await self.presence.get(sn)
            stream_state = agent_view.stream.state if agent_view.stream else "stopped"
            if stream_state != "running":
                raise HTTPException(status_code=409, detail="stream_not_running")

        lease_ttl = (
            ttl_sec if ttl_sec is not None else settings.remote_input.lease_ttl_sec
        )

        media_channel = "exclusive"
        if scope == "stream" and channel in ("desktop", "camera"):
            agent = await self.presence.get(sn)
            if (
                agent.online
                and not agent.stale
                and "media_channels_v1" in (agent.capabilities or [])
            ):
                if (
                    not owner_session_id
                    or not owner_user_id
                    or owner_user_id == "unknown"
                ):
                    raise HTTPException(403, "session_required")
                media_channel = channel
        try:
            lease = await self.leases.acquire(
                media_channel=media_channel,
                org_id=org_id,
                device_id=device_id,
                sn=sn,
                owner_user_id=owner_user_id,
                owner_role=norm_role,
                ttl_sec=lease_ttl,
                scope=scope,
                owner_session_id=owner_session_id,
            )
        except LeaseConflictError as err:
            log_audit(
                "lease_conflict",
                lease_id=err.active_lease.lease_id,
                org_id=org_id,
                device_id=device_id,
                sn=sn,
                owner_user_id=err.active_lease.owner_user_id,
                code="lease_taken",
            )
            raise HTTPException(
                status_code=409,
                detail=err.to_dict(),
            )

        log_audit(
            "lease_acquired",
            lease_id=lease.lease_id,
            org_id=org_id,
            device_id=device_id,
            sn=sn,
            owner_user_id=owner_user_id,
        )
        return self._build_lease_response(lease)

    async def upgrade_scope(
        self,
        lease_id: UUID,
        org_id: int,
        new_scope: LeaseScope,
        caller_user_id: str,
        caller_session_id: str,
        caller_role: str,
        is_superuser: bool = False,
    ) -> LeaseResponse:
        lease = await self.leases.get(lease_id)
        if lease is None or not lease.is_active():
            raise HTTPException(status_code=404, detail="lease not found or expired")

        if not is_superuser and lease.org_id != org_id:
            raise HTTPException(
                status_code=403, detail="cross-tenant lease access forbidden"
            )

        if not is_superuser:
            if lease.owner_user_id != caller_user_id:
                raise HTTPException(status_code=403, detail="lease ownership mismatch")
            if caller_session_id and lease.owner_session_id != caller_session_id:
                raise HTTPException(status_code=403, detail="lease session mismatch")

        norm_role = str(caller_role).strip().lower()
        self._validate_role_and_scope(norm_role, new_scope, is_superuser=is_superuser)

        if new_scope == "view":
            agent_view = await self.presence.get(lease.sn)
            stream_state = agent_view.stream.state if agent_view.stream else "stopped"
            if stream_state != "running":
                raise HTTPException(status_code=409, detail="stream_not_running")

        try:
            upgraded = await self.leases.upgrade_scope(lease_id, new_scope)
        except LeaseConflictError as exc:
            raise HTTPException(status_code=409, detail=exc.to_dict()) from exc
        if upgraded is None:
            raise HTTPException(status_code=404, detail="lease not found or expired")

        log_audit(
            "lease_scope_upgraded",
            lease_id=upgraded.lease_id,
            org_id=upgraded.org_id,
            device_id=upgraded.device_id,
            sn=upgraded.sn,
            owner_user_id=upgraded.owner_user_id,
            code=new_scope,
        )
        return self._build_lease_response(upgraded)

    async def keepalive_lease(
        self,
        lease_id: UUID,
        org_id: int | None = None,
        caller_user_id: str | None = None,
        caller_session_id: str | None = None,
        is_superuser: bool = False,
        wait_ack: bool = False,
        timeout_sec: float | None = None,
    ) -> LeaseResponse:
        lease = await self.leases.get(lease_id)
        from core.camera.media_clock import camera_media_clock

        camera3 = lease.camera_scoped if lease else False
        if camera3 is None:
            camera3 = camera_media_clock.scoped(
                await camera_media_clock.client.hgetall(f"l4d:lease:{lease_id}")
            )
        if lease is None or (not camera3 and not lease.is_active()):
            raise HTTPException(status_code=404, detail="lease not found or expired")
        if lease.scope == "files":
            raise HTTPException(status_code=409, detail="use_file_manager_control")

        effective_org_id = lease.org_id if org_id is None else org_id
        if org_id is None:
            is_superuser = True

        if not is_superuser and lease.org_id != effective_org_id:
            raise HTTPException(
                status_code=403, detail="cross-tenant lease access forbidden"
            )

        if not is_superuser:
            if caller_user_id and lease.owner_user_id != caller_user_id:
                raise HTTPException(status_code=403, detail="lease ownership mismatch")
            if caller_session_id and lease.owner_session_id != caller_session_id:
                raise HTTPException(status_code=403, detail="lease session mismatch")

        ttl_sec = getattr(lease, "ttl_sec", None) or settings.remote_input.lease_ttl_sec
        old_expires_at = lease.expires_at
        if camera3:
            try:
                touched = await camera_media_clock.touch(lease, ttl_sec)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from None
        else:
            touched = await self.leases.touch(lease_id, ttl_sec)
        if touched is None:
            raise HTTPException(status_code=404, detail="lease not found or expired")

        if (
            camera3 or touched.media_channel != "exclusive"
        ) and touched.stream_instance_id is None:
            # The acquired publisher lease has not reserved a camera attempt yet.
            # This is lease-only keepalive, never a claimed camera RENEW.
            return self._build_lease_response(touched, renew_status="server_accepted")

        document = await video_control.store.get(touched.sn)
        video_state = document.get("stream")
        if (
            video_state
            and video_state["state"] in ("starting", "running")
            and video_state["start"]["lease_id"] == str(touched.lease_id)
        ):
            start = video_state["start"]
            current_ms = int(time.time() * 1000)
            deadline = int(touched.expires_at.timestamp() * 1000)
            checkpoint = wait_ack and touched.media_channel == "desktop"
            factory = DesktopCheckpoint if checkpoint else video_wire.LeaseRenew
            command = factory(
                v=2,
                type="lease_renew",
                command_id=str(uuid4()),
                sn=touched.sn,
                lease_id=str(touched.lease_id),
                stream_instance_id=start["stream_instance_id"],
                agent_instance_id=start["agent_instance_id"],
                descriptor_revision=start["descriptor"]["descriptor_revision"],
                issued_at_ms=current_ms,
                expires_at_ms=min(current_ms + 5000, deadline),
                lease_expires_at_ms=deadline,
            )
            receipt = (
                await self.pending.register(
                    command_id=UUID(command.command_id),
                    lease_id=touched.lease_id,
                    sn=touched.sn,
                    cmd_type="desktop_checkpoint",
                    timeout_sec=timeout_sec or 2.0,
                )
                if checkpoint
                else None
            )
            try:
                await send_ctl_command(
                    touched.sn, command, ttl_ms=command.expires_at_ms - current_ms
                )
                await video_control.store.retain(touched.sn, start, ttl_sec)
                if receipt is None:
                    return self._build_lease_response(
                        touched, renew_status="server_accepted"
                    )
                try:
                    ack = await receipt
                except TimeoutError:
                    return self._build_lease_response(
                        touched, "terminal_timeout", False
                    )
                if (
                    ack.result != "renewed"
                    or ack.applied_deadline_ms != deadline
                    or ack.stream_instance_id != touched.stream_instance_id
                    or str(ack.stream_instance_id) != command.stream_instance_id
                ):
                    return self._build_lease_response(touched, "terminal_nack", False)
                return self._build_lease_response(
                    touched, "terminal_applied", True, deadline
                )
            finally:
                if receipt is not None:
                    receipt.cancel()

        camera_record = document.get("camera_stream")
        if camera_record and (
            camera_record["start"]["lease_id"] != str(touched.lease_id)
            or camera_record["start"]["publisher"]["stream_instance_id"]
            != str(touched.stream_instance_id)
        ):
            camera_record = None
        if camera3 and (
            not camera_record
            or camera_record.get("state") not in ("starting", "running")
        ):
            raise HTTPException(409, "camera_stream_not_live")
        if camera_record:
            from core.camera.control import epoch_of
            from core.camera.producer import renew_command

            camera_epoch = epoch_of(camera_record)
            if camera_record.get("admission_revision"):
                from core.camera.runtime import camera_runtime

                try:
                    cmd = await camera_runtime.command(
                        "renew_live", camera_epoch, touched
                    )
                except ValueError as exc:
                    raise HTTPException(409, str(exc)) from exc
            else:
                cmd = renew_command(camera_epoch, touched, int(time.time() * 1000))
                from core.camera.control import camera_control

                # Refresh only the existing publisher metadata after a validated
                # renewal. This changes no immutable START or authority deadline.
                retained = await camera_control.update(
                    camera_epoch,
                    expected_states=("starting", "running"),
                    authority_service=self,
                    last_renew_command_id=str(cmd.command_id),
                )
                if retained is None:
                    raise HTTPException(409, "camera_stream_not_live")

        else:
            cmd = CtlLeaseRenew(
                command_id=uuid4(),
                lease_id=touched.lease_id,
                ttl_sec=getattr(touched, "ttl_sec", ttl_sec),
                expires_at_ms=int(touched.expires_at.timestamp() * 1000),
                timestamp=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            )

        from core.camera.runtime_wire import CameraRuntimeCommand

        future = (
            None
            if not wait_ack or isinstance(cmd, CameraRuntimeCommand)
            else await self.pending.register(
                command_id=cmd.command_id,
                lease_id=touched.lease_id,
                sn=touched.sn,
                cmd_type="lease_renew",
                timeout_sec=timeout_sec or 5.0,
            )
        )

        if not isinstance(cmd, CameraRuntimeCommand):
            try:
                if (
                    self.publisher is not None
                    and self.publisher is not default_control_publisher
                ):
                    await self.publisher.publish_control_command(touched.sn, cmd)
                else:
                    await send_ctl_command(
                        touched.sn, cmd, ttl_ms=int(cmd.ttl_sec * 1000)
                    )
            except Exception as exc:  # noqa: BLE001
                log.warning(
                    "Failed to publish ctl lease_renew for sn=%s: %s", touched.sn, exc
                )
                touched.expires_at = old_expires_at
                await self.pending.resolve(
                    cmd.command_id,
                    PendingResult(
                        result="unconfirmed", code="publish_error", message=str(exc)
                    ),
                )
                raise HTTPException(status_code=503, detail="broker publish failed")

        # Check race with concurrent release
        current = await self.leases.get(lease_id)
        if current is None or current.revoked_reason is not None:
            raise HTTPException(status_code=404, detail="lease not found or expired")

        renew_status = "server_accepted"
        terminal_healthy: bool | None = None
        applied_deadline_ms: int | None = None

        if wait_ack:
            ack_wait = timeout_sec or 2.0
            try:
                from core.camera.runtime_wire import CameraRuntimeCommand

                if isinstance(cmd, CameraRuntimeCommand):
                    from core.camera.runtime import camera_runtime

                    res = await camera_runtime.wait_ack(cmd, ack_wait)
                else:
                    if future is None:
                        raise RuntimeError("Missing renewal receipt")
                    res = await asyncio.wait_for(future, timeout=ack_wait)
                if res.result in (
                    "renewed",
                    "accepted",
                    "injected",
                    "started",
                    "already_running",
                ):
                    renew_status = "terminal_applied"
                    terminal_healthy = True
                    applied_deadline_ms = (
                        res.applied_deadline_ms
                        or res.expires_at_ms
                        or cmd.expires_at_ms
                    )
                elif res.result == "nack":
                    renew_status = "terminal_nack"
                    terminal_healthy = False
            except TimeoutError:
                renew_status = "terminal_timeout"
                terminal_healthy = False

        log_audit(
            "lease_keepalive",
            lease_id=touched.lease_id,
            org_id=touched.org_id,
            device_id=touched.device_id,
            sn=touched.sn,
            owner_user_id=touched.owner_user_id,
            command_id=str(cmd.command_id),
            renew_status=renew_status,
        )
        return self._build_lease_response(
            touched,
            renew_status=renew_status,
            terminal_healthy=terminal_healthy,
            applied_deadline_ms=applied_deadline_ms,
        )

    async def keepalive(
        self,
        lease_id: UUID,
        org_id: int | None = None,
        caller_user_id: str | None = None,
        caller_session_id: str | None = None,
        is_superuser: bool = False,
        wait_ack: bool = False,
        timeout_sec: float | None = None,
    ) -> LeaseResponse:
        return await self.keepalive_lease(
            lease_id=lease_id,
            org_id=org_id,
            caller_user_id=caller_user_id,
            caller_session_id=caller_session_id,
            is_superuser=is_superuser,
            wait_ack=wait_ack,
            timeout_sec=timeout_sec,
        )

    async def release(
        self,
        lease_id: UUID,
        org_id: int,
        caller_user_id: str | None = None,
        caller_session_id: str | None = None,
        is_superuser: bool = False,
        channel: str = "http",
        request_id: str | None = None,
    ) -> None:
        lease = await self.leases.get(lease_id)
        if lease is None:
            raise HTTPException(status_code=404, detail="lease not found")

        if not is_superuser and lease.org_id != org_id:
            raise HTTPException(
                status_code=403, detail="cross-tenant lease access forbidden"
            )

        if not is_superuser:
            if caller_user_id and lease.owner_user_id != caller_user_id:
                raise HTTPException(status_code=403, detail="lease ownership mismatch")
            if caller_session_id and lease.owner_session_id != caller_session_id:
                raise HTTPException(status_code=403, detail="lease session mismatch")

        if lease.revoked_reason is not None:
            log_audit(
                "lease_release_duplicate",
                lease_id=lease.lease_id,
                org_id=lease.org_id,
                device_id=lease.device_id,
                sn=lease.sn,
                owner_user_id=lease.owner_user_id,
                channel=channel,
                reason=lease.revoked_reason,
                request_id=request_id,
                code="noop_already_released",
            )
            return

        await self.leases.revoke(lease_id, reason="released")
        await self.pending.cancel_for_lease(lease_id, reason="released")

        log_audit(
            "lease_released",
            lease_id=lease.lease_id,
            org_id=lease.org_id,
            device_id=lease.device_id,
            sn=lease.sn,
            owner_user_id=lease.owner_user_id,
            channel=channel,
            reason="released",
            request_id=request_id,
        )

    async def release_by_owner(
        self,
        user_id: str,
        session_id: str | None = None,
    ) -> dict[str, int]:
        revoked = await self.leases.revoke_by_owner(
            user_id, session_id, reason="owner_logout"
        )
        for lse in revoked:
            await self.pending.cancel_for_lease(lse.lease_id, reason="owner_logout")
            log_audit(
                "lease_released_by_owner",
                lease_id=lse.lease_id,
                org_id=lse.org_id,
                device_id=lse.device_id,
                sn=lse.sn,
                owner_user_id=user_id,
            )
        return {"revoked_count": len(revoked)}

    async def get_status(
        self,
        session: AsyncSession,
        sn: str,
        org_id: int,
        channel: str | None = None,
    ) -> StatusResponse:
        device_id = await DeviceRepo.get_device_id(session, sn=sn, org_id=org_id)
        if device_id is None:
            raise HTTPException(
                status_code=403,
                detail="device not available for organization",
            )

        agent_view = await self.presence.get(sn)
        active_lease = (
            await self.leases.get_active(sn, channel) if channel == "desktop" else None
        )
        if not active_lease:
            active_lease = await self.leases.get_active(sn)
            if (
                channel == "desktop"
                and active_lease
                and active_lease.media_channel == "camera"
            ):
                active_lease = None
        if "media_channels_v1" in (agent_view.capabilities or []):
            # A single last-writer-wins presence stream cannot describe two publishers.
            agent_view = agent_view.model_copy(update={"stream": None})

        if active_lease is not None and active_lease.is_active():
            lease_view = LeaseStatusView(
                media_channel=active_lease.media_channel,
                active=True,
                lease_id=active_lease.lease_id,
                scope=active_lease.scope,
                owner_role=active_lease.owner_role,
                owner_user_id=active_lease.owner_user_id,
                owner_masked=mask_user_id(active_lease.owner_user_id),
                expires_at=active_lease.expires_at.isoformat(),
                stream_instance_id=active_lease.stream_instance_id,
                selected_desktop_id=active_lease.selected_desktop_id,
                stream_state=active_lease.stream_state,
                stream_mode=active_lease.stream_mode,
            )
        else:
            lease_view = LeaseStatusView(active=False)

        return StatusResponse(sn=sn, agent=agent_view, lease=lease_view)

    async def get_inventory(
        self,
        session: AsyncSession,
        sn: str,
        org_id: int,
        refresh: bool = False,
        caller_user_id: str | None = None,
        caller_session_id: str | None = None,
        is_superuser: bool = False,
    ) -> InventoryInfo:
        device_id = await DeviceRepo.get_device_id(session, sn=sn, org_id=org_id)
        if device_id is None:
            raise HTTPException(
                status_code=403,
                detail="device not available for organization",
            )

        if refresh:
            active_lease = await self.leases.get_active(sn)
            if active_lease is None or not active_lease.is_active():
                raise HTTPException(
                    status_code=409, detail="lease_required_for_refresh"
                )
            if not is_superuser:
                if caller_user_id and active_lease.owner_user_id != caller_user_id:
                    raise HTTPException(
                        status_code=403, detail="lease ownership mismatch"
                    )
                if (
                    caller_session_id
                    and active_lease.owner_session_id != caller_session_id
                ):
                    raise HTTPException(
                        status_code=403, detail="lease session mismatch"
                    )

            cmd_id = uuid4()
            now_ms = int(time.time() * 1000)
            timeout_sec = settings.remote_input.inventory_timeout_sec
            ttl_ms = int(timeout_sec * 1000)

            cmd = InventoryGetCommand(
                command_id=cmd_id,
                lease_id=active_lease.lease_id,
                sn=sn,
                issued_at_ms=now_ms,
                expires_at_ms=now_ms + ttl_ms,
            )
            future = await self.pending.register(
                command_id=cmd_id,
                lease_id=active_lease.lease_id,
                sn=sn,
                cmd_type="inventory_get",
                timeout_sec=float(timeout_sec),
            )
            await send_ctl_command(sn, cmd, ttl_ms=ttl_ms)

            try:
                res = await asyncio.wait_for(future, timeout=float(timeout_sec))
            except TimeoutError:
                raise HTTPException(status_code=504, detail="terminal_timeout")

            if res.result == "nack":
                raise HTTPException(
                    status_code=409, detail=res.code or "inventory_failed"
                )
            if res.inventory is not None:
                await self.presence.update_inventory(sn, res.inventory)

        return await self.presence.get_inventory(sn)

    async def stream_start(
        self,
        lease_id: UUID,
        org_id: int,
        mode: Literal["desktop", "usb-camera"],
        source_id: str,
        profile: str = "default",
        caller_user_id: str | None = None,
        caller_session_id: str | None = None,
        is_superuser: bool = False,
    ) -> StreamStartResponse:
        lease = await self.leases.get(lease_id)
        if lease is None or not lease.is_active():
            raise HTTPException(status_code=409, detail="lease inactive")

        if not is_superuser and lease.org_id != org_id:
            raise HTTPException(
                status_code=403, detail="cross-tenant lease access forbidden"
            )

        if not is_superuser:
            if caller_user_id and lease.owner_user_id != caller_user_id:
                raise HTTPException(status_code=403, detail="lease ownership mismatch")
            if caller_session_id and lease.owner_session_id != caller_session_id:
                raise HTTPException(status_code=403, detail="lease session mismatch")

        if lease.scope not in ("stream", "input"):
            raise HTTPException(status_code=403, detail="scope_not_allowed")

        if lease.media_channel != "exclusive":
            raise HTTPException(409, "channel_requires_negotiation")
        async with video_control.legacy_start(lease, mode, source_id, profile):
            return await self._start_legacy_stream(lease, mode, source_id, profile)

    async def _start_legacy_stream(
        self,
        lease: Lease,
        mode: Literal["desktop", "usb-camera"],
        source_id: str,
        profile: str,
    ) -> StreamStartResponse:
        lease_id = lease.lease_id
        current_lease = await self.leases.get(lease_id)
        if current_lease is None or not current_lease.is_active():
            raise HTTPException(status_code=409, detail="lease inactive")
        lease = current_lease
        if lease.scope not in ("stream", "input"):
            raise HTTPException(status_code=403, detail="scope_not_allowed")
        video_state = (await video_control.store.get(lease.sn)).get("stream")
        if video_state and video_state["state"] in ("starting", "running", "stopping"):
            raise HTTPException(status_code=409, detail="stream_conflict")

        if lease.stream_instance_id is not None and lease.stream_mode == mode:
            # Если источник совпадает с текущим работающим источником:
            current_source = (
                lease.selected_desktop_id
                if mode == "desktop"
                else getattr(lease, "selected_camera_id", None)
            )
            if (
                current_source == source_id or not source_id
            ) and lease.stream_profile == profile:
                log.info(
                    "stream_start idempotent: stream already running for lease %s (instance %s)",
                    lease_id,
                    lease.stream_instance_id,
                )
                return StreamStartResponse(
                    stream_instance_id=lease.stream_instance_id,
                    result="already_running",
                    state="running",
                )

        if lease.stream_instance_id is not None:
            raise HTTPException(status_code=409, detail="stream_conflict")

        stream_instance_id = uuid4()
        cmd_id = uuid4()
        now_ms = int(time.time() * 1000)
        timeout_sec = settings.remote_input.stream_start_timeout_sec
        ttl_ms = int(timeout_sec * 1000)

        cmd = StreamStartCommand(
            command_id=cmd_id,
            lease_id=lease.lease_id,
            sn=lease.sn,
            mode=mode,
            source_id=source_id,
            profile=profile,
            stream_instance_id=stream_instance_id,
            issued_at_ms=now_ms,
            expires_at_ms=now_ms + ttl_ms,
        )

        future = await self.pending.register(
            command_id=cmd_id,
            lease_id=lease.lease_id,
            sn=lease.sn,
            cmd_type="stream_start",
            timeout_sec=float(timeout_sec),
        )

        await send_ctl_command(lease.sn, cmd, ttl_ms=ttl_ms)

        try:
            res = await asyncio.wait_for(future, timeout=float(timeout_sec))
        except TimeoutError:
            raise HTTPException(status_code=504, detail="terminal_timeout")

        if res.result == "nack":
            raise HTTPException(
                status_code=409, detail=res.code or "stream_start_failed"
            )

        if res.result in ("started", "already_running", "switched"):
            final_instance_id = (
                lease.stream_instance_id
                if (
                    res.result == "already_running"
                    and lease.stream_instance_id is not None
                )
                else (res.stream_instance_id or stream_instance_id)
            )
            lease.stream_instance_id = final_instance_id
            lease.stream_profile = profile
            lease.stream_contract_version = 1
            lease.stream_state = res.state or "running"
            lease.stream_mode = mode
            if mode == "desktop":
                inv = await self.presence.get_inventory(lease.sn)
                matched_disp = next(
                    (d for d in inv.displays if d.desktop_id == source_id), None
                )
                lease.selected_desktop_id = source_id
                lease.selected_session_id = (
                    matched_disp.session_id if matched_disp else None
                )
                lease.selected_camera_id = None
            else:
                lease.selected_desktop_id = None
                lease.selected_session_id = None
                lease.selected_camera_id = source_id

            await self.leases.save_stream(lease, None)

        else:
            raise HTTPException(status_code=504, detail="terminal_unconfirmed")

        return StreamStartResponse(
            stream_instance_id=final_instance_id,
            result=res.result,
            state=res.state or "running",
        )

    async def stream_stop(
        self,
        lease_id: UUID,
        org_id: int,
        caller_user_id: str | None = None,
        caller_session_id: str | None = None,
        is_superuser: bool = False,
    ) -> StreamStopResponse:
        lease = await self.leases.get(lease_id)
        if lease is None or not lease.is_active():
            raise HTTPException(status_code=409, detail="lease inactive")

        if not is_superuser and lease.org_id != org_id:
            raise HTTPException(
                status_code=403, detail="cross-tenant lease access forbidden"
            )

        if not is_superuser:
            if caller_user_id and lease.owner_user_id != caller_user_id:
                raise HTTPException(status_code=403, detail="lease ownership mismatch")
            if caller_session_id and lease.owner_session_id != caller_session_id:
                raise HTTPException(status_code=403, detail="lease session mismatch")

        if lease.scope not in ("stream", "input"):
            raise HTTPException(status_code=403, detail="scope_not_allowed")

        if await video_control.stop_for_lease(
            lease, send_ctl_command, "user_requested"
        ):
            old_stream = lease.stream_instance_id
            lease.stream_instance_id = None
            lease.stream_state = "stopped"
            await self.leases.save_stream(lease, old_stream)
            return StreamStopResponse(result="stopped", state="stopped")

        if lease.stream_instance_id is None:
            log.info("stream_stop idempotent: no active stream for lease %s", lease_id)
            return StreamStopResponse(
                result="already_stopped",
                state="stopped",
            )

        cmd_id = uuid4()
        now_ms = int(time.time() * 1000)
        timeout_sec = 10.0
        ttl_ms = int(timeout_sec * 1000)

        cmd = StreamStopCommand(
            command_id=cmd_id,
            lease_id=lease.lease_id,
            sn=lease.sn,
            stream_instance_id=lease.stream_instance_id,
            issued_at_ms=now_ms,
            expires_at_ms=now_ms + ttl_ms,
        )

        future = await self.pending.register(
            command_id=cmd_id,
            lease_id=lease.lease_id,
            sn=lease.sn,
            cmd_type="stream_stop",
            timeout_sec=float(timeout_sec),
        )

        await send_ctl_command(lease.sn, cmd, ttl_ms=ttl_ms)

        try:
            res = await asyncio.wait_for(future, timeout=float(timeout_sec))
        except TimeoutError:
            raise HTTPException(status_code=504, detail="terminal_timeout")

        if res.result == "unconfirmed":
            raise HTTPException(409, detail=res.code or "stream_stop_unconfirmed")
        if res.result == "nack" and res.code not in (
            "already_stopped",
            "stream_not_running",
            "stream_not_found",
        ):
            raise HTTPException(
                status_code=409, detail=res.code or "stream_stop_failed"
            )
        previous = lease.stream_instance_id
        lease.stream_instance_id = None
        lease.stream_mode = None
        lease.selected_desktop_id = None
        lease.selected_session_id = None
        lease.selected_camera_id = None
        lease.stream_state = "stopped"
        await self.leases.save_stream(lease, previous)
        if res.result == "nack":
            return StreamStopResponse(result="already_stopped", state="stopped")
        return StreamStopResponse(
            result=res.result or "stopped",
            state=res.state or "stopped",
        )

    async def check_consumer_compatibility(self, sn: str, action: str) -> None:
        agent_status = await self.presence.get(sn)
        if action in ("mouse_drag", "mouse_wheel"):
            if action not in (agent_status.capabilities or []):
                raise HTTPException(
                    status_code=409, detail="consumer_version_unsupported"
                )
            return
        min_ver = _parse_semver(settings.remote_input.min_quick_actions_agent_version)
        agent_ver = _parse_semver(agent_status.version)
        capabilities = agent_status.capabilities or []

        has_capability = (
            "quick_actions" in capabilities
            or "shortcut_action" in capabilities
            or (action == "right_click" and "right_click" in capabilities)
        )

        if not (has_capability or (agent_status.version and agent_ver >= min_ver)):
            raise HTTPException(
                status_code=409,
                detail="consumer_version_unsupported",
            )

    def _check_shortcut_policy(self, lease: Lease, action: str) -> None:
        if action == "f12":
            allowed = (
                settings.remote_input.allow_f12
                or settings.remote_input.app_profile
                or getattr(lease, "profile", None)
                in ("app", "developer", "diagnostics")
            )
            if not allowed:
                raise HTTPException(
                    status_code=403,
                    detail="action_blocked_policy",
                )
        elif action in ("alt_f4", "win_d"):
            allowed_sns = {
                sn.strip()
                for sn in settings.remote_input.maintenance_shortcut_sns.split(",")
                if sn.strip()
            }
            allowed = (
                (action == "alt_f4" and settings.remote_input.allow_alt_f4)
                or (action == "win_d" and settings.remote_input.allow_win_d)
                or settings.remote_input.maintenance_profile
                or lease.sn in allowed_sns
                or getattr(lease, "profile", None) == "maintenance"
            )
            if not allowed:
                raise HTTPException(
                    status_code=403,
                    detail="action_blocked_policy",
                )

    def _validate_input_command(
        self,
        lease: Lease,
        org_id: int,
        caller_user_id: str | None,
        caller_session_id: str | None,
        desktop_id: str | None = None,
        source_id: str | None = None,
        stream_instance_id: UUID | None = None,
        is_superuser: bool = False,
    ) -> None:
        if not lease.is_active():
            raise HTTPException(status_code=409, detail="lease inactive")

        if not is_superuser and lease.org_id != org_id:
            raise HTTPException(
                status_code=403, detail="cross-tenant lease access forbidden"
            )

        if not is_superuser:
            if caller_user_id and lease.owner_user_id != caller_user_id:
                raise HTTPException(status_code=403, detail="lease ownership mismatch")
            if caller_session_id and lease.owner_session_id != caller_session_id:
                raise HTTPException(status_code=403, detail="lease session mismatch")

        if lease.scope != "input":
            raise HTTPException(status_code=403, detail="scope_not_allowed")

        if lease.stream_mode is None and lease.scope in ("stream", "input"):
            lease.stream_mode = "desktop"

        if lease.stream_mode != "desktop":
            raise HTTPException(
                status_code=409, detail="input_not_allowed_in_camera_mode"
            )

        chosen_source = desktop_id or source_id
        if chosen_source is not None and chosen_source != lease.selected_desktop_id:
            raise HTTPException(status_code=409, detail="desktop_mismatch")

        if (
            stream_instance_id is not None
            and stream_instance_id != lease.stream_instance_id
        ):
            raise HTTPException(status_code=409, detail="stream_mismatch")

    async def pointer_move(
        self,
        lease_id: UUID,
        org_id: int,
        x: int,
        y: int,
        desktop_id: str | None = None,
        source_id: str | None = None,
        stream_instance_id: UUID | None = None,
        caller_user_id: str | None = None,
        caller_session_id: str | None = None,
        is_superuser: bool = False,
        skip_rate_limit: bool = False,
    ) -> dict[str, bool]:
        lease = await self.leases.get(lease_id)
        if lease is None:
            raise HTTPException(status_code=409, detail="lease inactive")

        self._validate_input_command(
            lease,
            org_id,
            caller_user_id,
            caller_session_id,
            desktop_id=desktop_id,
            source_id=source_id,
            stream_instance_id=stream_instance_id,
            is_superuser=is_superuser,
        )

        if not skip_rate_limit:
            allowed = await self.limiter.check_rate_limit(
                lease_id,
                "pointer_move",
                settings.remote_input.move_rate_per_sec,
            )
            if not allowed:
                raise HTTPException(status_code=429, detail="rate limited")

        now_ms = int(time.time() * 1000)
        command_id = uuid4()
        cmd = PointerMoveCommand(
            command_id=command_id,
            lease_id=lease.lease_id,
            sn=lease.sn,
            x=x,
            y=y,
            desktop_id=lease.selected_desktop_id,
            source_id=lease.selected_desktop_id,
            stream_instance_id=lease.stream_instance_id,
            issued_at_ms=now_ms,
            expires_at_ms=now_ms + settings.remote_input.move_ttl_ms,
        )

        await send_ctl_command(lease.sn, cmd, settings.remote_input.move_ttl_ms)
        return {"accepted": True}

    async def mouse_action(
        self,
        lease_id: UUID,
        org_id: int,
        action: Literal["mouse_drag", "mouse_wheel"],
        x: int,
        y: int,
        to_x: int | None = None,
        to_y: int | None = None,
        delta: int | None = None,
        desktop_id: str | None = None,
        source_id: str | None = None,
        stream_instance_id: UUID | None = None,
        caller_user_id: str | None = None,
        caller_session_id: str | None = None,
        is_superuser: bool = False,
    ) -> dict[str, bool]:
        lease = await self.leases.get(lease_id)
        if lease is None:
            raise HTTPException(status_code=409, detail="lease inactive")
        self._validate_input_command(
            lease,
            org_id,
            caller_user_id,
            caller_session_id,
            desktop_id=desktop_id,
            source_id=source_id,
            stream_instance_id=stream_instance_id,
            is_superuser=is_superuser,
        )
        await self.check_consumer_compatibility(lease.sn, action)
        allowed = await self.limiter.check_rate_limit(
            lease_id,
            "mouse_click",
            settings.remote_input.click_rate_per_sec,
        )
        if not allowed:
            raise HTTPException(status_code=429, detail="rate limited")
        now_ms = int(time.time() * 1000)
        common: dict[str, Any] = {
            "command_id": uuid4(),
            "lease_id": lease.lease_id,
            "sn": lease.sn,
            "x": x,
            "y": y,
            "desktop_id": lease.selected_desktop_id,
            "source_id": lease.selected_desktop_id,
            "stream_instance_id": lease.stream_instance_id,
            "issued_at_ms": now_ms,
            "expires_at_ms": now_ms + settings.remote_input.click_ttl_ms,
        }
        if action == "mouse_drag":
            if to_x is None or to_y is None:
                raise HTTPException(status_code=422, detail="drag destination missing")
            command = MouseDragCommand(**common, to_x=to_x, to_y=to_y)
        else:
            if delta is None or delta == 0:
                raise HTTPException(status_code=422, detail="wheel delta missing")
            command = MouseWheelCommand(**common, delta=delta)
        await send_ctl_command(lease.sn, command, settings.remote_input.click_ttl_ms)
        return {"accepted": True}

    async def mouse_click(
        self,
        lease_id: UUID,
        org_id: int,
        x: int,
        y: int,
        button: Literal["left", "right"] = "left",
        client_ref: str | None = None,
        desktop_id: str | None = None,
        source_id: str | None = None,
        stream_instance_id: UUID | None = None,
        caller_user_id: str | None = None,
        caller_session_id: str | None = None,
        is_superuser: bool = False,
        skip_rate_limit: bool = False,
    ) -> ClickResult:
        lease = await self.leases.get(lease_id)
        if lease is None:
            raise HTTPException(status_code=409, detail="lease inactive")

        self._validate_input_command(
            lease,
            org_id,
            caller_user_id,
            caller_session_id,
            desktop_id=desktop_id,
            source_id=source_id,
            stream_instance_id=stream_instance_id,
            is_superuser=is_superuser,
        )

        if button == "right":
            await self.check_consumer_compatibility(lease.sn, "right_click")

        if not skip_rate_limit:
            allowed = await self.limiter.check_rate_limit(
                lease_id,
                "mouse_click",
                settings.remote_input.click_rate_per_sec,
            )
            if not allowed:
                raise HTTPException(status_code=429, detail="rate limited")

        command_id = uuid4()
        now_ms = int(time.time() * 1000)
        t_start = time.monotonic()

        cmd = MouseClickCommand(
            command_id=command_id,
            lease_id=lease.lease_id,
            sn=lease.sn,
            x=x,
            y=y,
            button=button,
            desktop_id=lease.selected_desktop_id,
            source_id=lease.selected_desktop_id,
            stream_instance_id=lease.stream_instance_id,
            issued_at_ms=now_ms,
            expires_at_ms=now_ms + settings.remote_input.click_ttl_ms,
        )

        future = await self.pending.register(
            command_id=command_id,
            lease_id=lease.lease_id,
            sn=lease.sn,
            cmd_type="mouse_click",
            timeout_sec=settings.remote_input.click_ack_timeout_ms / 1000.0,
        )

        await send_ctl_command(lease.sn, cmd, settings.remote_input.click_ttl_ms)

        timeout_sec = settings.remote_input.click_ack_timeout_ms / 1000.0
        try:
            pending_res = await asyncio.wait_for(future, timeout=timeout_sec)
        except TimeoutError:
            pending_res = None

        latency_ms = int((time.monotonic() - t_start) * 1000)

        if pending_res is None:
            log_audit(
                "command_dispatch",
                lease_id=lease.lease_id,
                org_id=lease.org_id,
                device_id=lease.device_id,
                sn=lease.sn,
                cmd_type="mouse_click",
                result="unconfirmed",
                code="ack_timeout",
                latency_ms=latency_ms,
                owner_user_id=lease.owner_user_id,
            )
            return ClickResult(
                command_id=command_id,
                client_ref=client_ref,
                result="unconfirmed",
                code="ack_timeout",
                message="Click dispatch timeout (no ACK/NACK received)",
                latency_ms=latency_ms,
            )

        log_audit(
            "command_dispatch",
            lease_id=lease.lease_id,
            org_id=lease.org_id,
            device_id=lease.device_id,
            sn=lease.sn,
            cmd_type="mouse_click",
            result=pending_res.result,
            code=pending_res.code,
            latency_ms=latency_ms,
            owner_user_id=lease.owner_user_id,
        )

        res_type = _delivery_status(pending_res.result)

        return ClickResult(
            command_id=command_id,
            client_ref=client_ref,
            result=res_type,
            code=pending_res.code,
            message=pending_res.message,
            latency_ms=latency_ms,
        )

    async def shortcut_action(
        self,
        lease_id: UUID,
        org_id: int,
        action: ShortcutActionType,
        client_ref: str | None = None,
        desktop_id: str | None = None,
        source_id: str | None = None,
        stream_instance_id: UUID | None = None,
        caller_user_id: str | None = None,
        caller_session_id: str | None = None,
        is_superuser: bool = False,
        skip_rate_limit: bool = False,
    ) -> ShortcutResult:
        lease = await self.leases.get(lease_id)
        if lease is None:
            raise HTTPException(status_code=409, detail="lease inactive")

        self._validate_input_command(
            lease,
            org_id,
            caller_user_id,
            caller_session_id,
            desktop_id=desktop_id,
            source_id=source_id,
            stream_instance_id=stream_instance_id,
            is_superuser=is_superuser,
        )

        await self.check_consumer_compatibility(lease.sn, "shortcut_action")
        self._check_shortcut_policy(lease, action)

        if not skip_rate_limit:
            allowed = await self.limiter.check_rate_limit(
                lease_id,
                "shortcut_action",
                settings.remote_input.click_rate_per_sec,
            )
            if not allowed:
                raise HTTPException(status_code=429, detail="rate limited")

        command_id = uuid4()
        now_ms = int(time.time() * 1000)
        t_start = time.monotonic()

        cmd = ShortcutActionCommand(
            command_id=command_id,
            lease_id=lease.lease_id,
            sn=lease.sn,
            action=action,
            desktop_id=lease.selected_desktop_id,
            source_id=lease.selected_desktop_id,
            stream_instance_id=lease.stream_instance_id,
            issued_at_ms=now_ms,
            expires_at_ms=now_ms + settings.remote_input.click_ttl_ms,
        )

        future = await self.pending.register(
            command_id=command_id,
            lease_id=lease.lease_id,
            sn=lease.sn,
            cmd_type="shortcut_action",
            timeout_sec=settings.remote_input.click_ack_timeout_ms / 1000.0,
        )

        await send_ctl_command(lease.sn, cmd, settings.remote_input.click_ttl_ms)

        timeout_sec = settings.remote_input.click_ack_timeout_ms / 1000.0
        try:
            pending_res = await asyncio.wait_for(future, timeout=timeout_sec)
        except TimeoutError:
            pending_res = None

        latency_ms = int((time.monotonic() - t_start) * 1000)

        if pending_res is None:
            log_audit(
                "command_dispatch",
                lease_id=lease.lease_id,
                org_id=lease.org_id,
                device_id=lease.device_id,
                sn=lease.sn,
                cmd_type="shortcut_action",
                result="unconfirmed",
                code="ack_timeout",
                latency_ms=latency_ms,
                owner_user_id=lease.owner_user_id,
            )
            return ShortcutResult(
                command_id=command_id,
                client_ref=client_ref,
                result="unconfirmed",
                code="ack_timeout",
                message="Shortcut action dispatch timeout (no ACK/NACK received)",
                latency_ms=latency_ms,
            )

        log_audit(
            "command_dispatch",
            lease_id=lease.lease_id,
            org_id=lease.org_id,
            device_id=lease.device_id,
            sn=lease.sn,
            cmd_type="shortcut_action",
            result=pending_res.result,
            code=pending_res.code,
            latency_ms=latency_ms,
            owner_user_id=lease.owner_user_id,
        )

        res_type = _delivery_status(pending_res.result)

        return ShortcutResult(
            command_id=command_id,
            client_ref=client_ref,
            result=res_type,
            code=pending_res.code,
            message=pending_res.message,
            latency_ms=latency_ms,
        )

    async def key_event(
        self,
        lease_id: UUID,
        org_id: int,
        kind: Literal["down", "up", "press"],
        vk: int,
        text: str | None = None,
        client_ref: str | None = None,
        desktop_id: str | None = None,
        source_id: str | None = None,
        stream_instance_id: UUID | None = None,
        caller_user_id: str | None = None,
        caller_session_id: str | None = None,
        is_superuser: bool = False,
        skip_rate_limit: bool = False,
    ) -> KeyResult:
        if vk not in ALLOWED_VK_CODES:
            raise HTTPException(status_code=400, detail="vk_not_allowed")

        if text is not None and len(text) > 32:
            raise HTTPException(status_code=400, detail="text_too_long")

        lease = await self.leases.get(lease_id)
        if lease is None:
            raise HTTPException(status_code=409, detail="lease inactive")

        self._validate_input_command(
            lease,
            org_id,
            caller_user_id,
            caller_session_id,
            desktop_id=desktop_id,
            source_id=source_id,
            stream_instance_id=stream_instance_id,
            is_superuser=is_superuser,
        )

        if vk == 0x7B:  # VK_F12
            self._check_shortcut_policy(lease, "f12")

        if not skip_rate_limit:
            allowed = await self.limiter.check_rate_limit(
                lease_id,
                "key_event",
                settings.remote_input.move_rate_per_sec,
            )
            if not allowed:
                raise HTTPException(status_code=429, detail="rate limited")

        command_id = uuid4()
        now_ms = int(time.time() * 1000)
        t_start = time.monotonic()

        cmd = KeyEventCommand(
            command_id=command_id,
            lease_id=lease.lease_id,
            sn=lease.sn,
            desktop_id=lease.selected_desktop_id,
            stream_instance_id=lease.stream_instance_id,
            kind=kind,
            vk=vk,
            text=text,
            issued_at_ms=now_ms,
            expires_at_ms=now_ms + settings.remote_input.click_ttl_ms,
        )

        future = await self.pending.register(
            command_id=command_id,
            lease_id=lease.lease_id,
            sn=lease.sn,
            cmd_type="key_event",
            timeout_sec=settings.remote_input.click_ack_timeout_ms / 1000.0,
        )

        await send_ctl_command(lease.sn, cmd, settings.remote_input.click_ttl_ms)

        timeout_sec = settings.remote_input.click_ack_timeout_ms / 1000.0
        try:
            pending_res = await asyncio.wait_for(future, timeout=timeout_sec)
        except TimeoutError:
            pending_res = None

        latency_ms = int((time.monotonic() - t_start) * 1000)

        if pending_res is None:
            log_audit(
                "command_dispatch",
                lease_id=lease.lease_id,
                org_id=lease.org_id,
                device_id=lease.device_id,
                sn=lease.sn,
                cmd_type="key_event",
                result="unconfirmed",
                code="ack_timeout",
                latency_ms=latency_ms,
                owner_user_id=lease.owner_user_id,
            )
            return KeyResult(
                command_id=command_id,
                client_ref=client_ref,
                result="unconfirmed",
                code="ack_timeout",
                message="Key event dispatch timeout (no ACK/NACK received)",
                latency_ms=latency_ms,
            )

        log_audit(
            "command_dispatch",
            lease_id=lease.lease_id,
            org_id=lease.org_id,
            device_id=lease.device_id,
            sn=lease.sn,
            cmd_type="key_event",
            result=pending_res.result,
            code=pending_res.code,
            latency_ms=latency_ms,
            owner_user_id=lease.owner_user_id,
        )

        res_type = _delivery_status(pending_res.result)

        return KeyResult(
            command_id=command_id,
            client_ref=client_ref,
            result=res_type,
            code=pending_res.code,
            message=pending_res.message,
            latency_ms=latency_ms,
        )


remote_input_service = RemoteInputService()
