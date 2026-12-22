from __future__ import annotations

import asyncio
import secrets
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from uuid import UUID

from core import settings
from core.crud.device_repo import DeviceRepo
from core.diagnostics.schemas import (
    BackendErrorMessage,
    BrowserMessageAdapter,
    BrowserMessageType,
    CancelDiagnosticMessage,
    ExecDiagnosticMessage,
    StopLogMessage,
)
from core.diagnostics.service import DeviceTaskDiagnosticTaskSender, DiagnosticService
from core.diagnostics.sessions import (
    ConsoleInbox,
    DiagnosticSession,
)
from core.logging_config import setup_module_logger
from core.remote_input.leases import lease_registry
from fastapi import APIRouter, WebSocket, WebSocketDisconnect, status
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from api.internal_v1.internal_depends import Session_dep

log = setup_module_logger(__name__, "api_internal_diagnostics.log")
router = APIRouter(
    prefix=settings.api.internal_v1.diagnostics,
    tags=["Internal Diagnostics"],
    include_in_schema=False,
)


async def _resolve_websocket_org_id(websocket: WebSocket) -> int | None:
    """Accept only the internal gateway with a successful MenuBuilder decision."""
    secret = settings.auth.internal_service_key
    supplied = websocket.headers.get("X-Internal-Service-Key", "")
    if not secret or not secrets.compare_digest(secret.encode(), supplied.encode()):
        return None
    try:
        org = int(websocket.headers.get("X-Console-Org", ""))
    except ValueError:
        return None
    return org if org > 0 else None


async def _is_websocket_device_allowed(
    session: AsyncSession,
    *,
    sn: str,
    org_id: int,
) -> bool:
    async with session.begin():
        device_id = await DeviceRepo.get_device_id(
            session=session, sn=sn, org_id=org_id
        )
    return device_id is not None


async def _forward_session_queue(
    websocket: WebSocket,
    session: DiagnosticSession,
    forwarders: dict[UUID, asyncio.Task] | None = None,
    service: DiagnosticService | None = None,
) -> None:
    reason = "session_expired"
    sid = UUID(str(session.session_id))
    try:
        while True:
            remaining = (session.expires_at - datetime.now(UTC)).total_seconds()
            try:
                if remaining <= 0:
                    raise TimeoutError
                message = await asyncio.wait_for(session.queue.get(), timeout=remaining)
            except TimeoutError:
                await _send_error(websocket, "session_expired", sid)
                break
            try:
                await asyncio.wait_for(
                    websocket.send_text(message.model_dump_json()),
                    timeout=min(5.0, remaining),
                )
                if getattr(message, "eof", False):
                    reason = ""
                    break
                if isinstance(message, BackendErrorMessage):
                    reason = "output_overflow"
                    break
            finally:
                session.queue.task_done()
    except asyncio.CancelledError:
        # The socket owner sends the final cancellation on disconnect.
        raise
    except TimeoutError, WebSocketDisconnect, OSError, RuntimeError:
        reason = "output_unavailable"
    try:
        if service is not None and reason:
            await service.close_session(session.sn, sid, reason)
    except Exception:
        log.exception("Failed to stop interrupted diagnostics")
    finally:
        if forwarders is not None:
            forwarders.pop(sid, None)
        if service is not None:
            await service.registry.remove(session.sn, sid)


async def _send_error(
    websocket: WebSocket,
    error: str,
    session_id: UUID | None = None,
) -> None:
    async with asyncio.timeout(5):
        await websocket.send_json(
            BackendErrorMessage(session_id=session_id, error=error).model_dump(
                mode="json"
            )
        )


@router.websocket("/ws/devices/{sn}")
async def diagnostics_ws(websocket: WebSocket, sn: str, session: Session_dep) -> None:
    org_id = await _resolve_websocket_org_id(websocket)
    if org_id is None:
        log.warning("Diagnostics websocket rejected: missing/invalid org_id sn=%s", sn)
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    if not await _is_websocket_device_allowed(session, sn=sn, org_id=org_id):
        log.warning(
            "Diagnostics websocket rejected: device not allowed sn=%s org_id=%s",
            sn,
            org_id,
        )
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    try:
        grant_expiry = int(websocket.headers.get("X-Console-Expires", ""))
    except ValueError:
        grant_expiry = 0
    if grant_expiry <= datetime.now(UTC).timestamp():
        await websocket.close(code=4401, reason="admission_expired")
        return
    caller_user_id = websocket.headers.get("X-Console-User")
    caller_session_id = websocket.headers.get("X-Console-Session")
    raw_id = websocket.query_params.get("lease_id")
    if not raw_id:
        await websocket.close(code=4409, reason="lease_required")
        return
    try:
        lease_id = UUID(raw_id)
    except ValueError:
        await websocket.close(code=4409, reason="invalid_lease_id")
        return
    lease = await lease_registry.get(lease_id)
    if (
        lease is None
        or not lease.is_active()
        or lease.sn != sn
        or lease.org_id != org_id
    ):
        await websocket.close(code=4409, reason="lease_inactive")
        return
    if lease.scope != "console":
        await websocket.close(code=4409, reason="scope_mismatch")
        return
    if not caller_user_id or lease.owner_user_id != caller_user_id:
        await websocket.close(code=4409, reason="lease_not_owner")
        return
    if not caller_session_id or lease.owner_session_id != caller_session_id:
        await websocket.close(code=4409, reason="lease_session_mismatch")
        return

    if not await lease_registry.mark_ws_connected(lease_id):
        await websocket.close(code=4409, reason="lease_already_connected")
        return
    async with AsyncExitStack() as cleanup:
        cleanup.push_async_callback(lease_registry.mark_ws_disconnected, lease_id)
        revoked = await lease_registry.subscribe_revocation(lease_id)
        if revoked is None:
            await websocket.close(code=4409, reason="lease_inactive")
            return
        cleanup.push_async_callback(
            lease_registry.unsubscribe_revocation, lease_id, revoked
        )
        inbox = ConsoleInbox(sn, lease_id)
        listener = await inbox.listen()
        tasks = [listener]
        try:
            if not revoked.empty():
                await websocket.close(code=4409, reason="lease_inactive")
                return
            await websocket.accept()
            serving = asyncio.create_task(
                _serve_console(
                    websocket,
                    sn,
                    org_id,
                    lease_id,
                    grant_expiry,
                    inbox,
                    lease.device_id,
                )
            )
            revoked_task = asyncio.create_task(revoked.get())
            tasks.extend([serving, revoked_task])
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if serving in done:
                await serving
            else:
                await websocket.close(code=4409, reason="lease_inactive")
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def _serve_console(
    websocket: WebSocket,
    sn: str,
    org_id: int,
    lease_id: UUID,
    grant_expiry: int,
    inbox: ConsoleInbox,
    device_id: int,
) -> None:
    service = DiagnosticService(
        inbox,
        DeviceTaskDiagnosticTaskSender(org_id, device_id),
    )
    forwarders: dict[UUID, asyncio.Task] = {}

    def register_forwarder(diag_sess: DiagnosticSession) -> None:
        forwarders[UUID(str(diag_sess.session_id))] = asyncio.create_task(
            _forward_session_queue(websocket, diag_sess, forwarders, service)
        )

    try:
        while True:
            remaining = grant_expiry - datetime.now(UTC).timestamp()
            if remaining <= 0:
                await websocket.close(code=4401, reason="admission_expired")
                break
            try:
                raw_message = await asyncio.wait_for(
                    websocket.receive_text(), remaining
                )
            except TimeoutError:
                await websocket.close(code=4401, reason="admission_expired")
                break
            current = await lease_registry.get(lease_id)
            if current is None or not current.is_active() or current.scope != "console":
                await websocket.close(code=4409, reason="lease_inactive")
                break
            try:
                message = BrowserMessageAdapter.validate_json(raw_message)
            except ValidationError as exc:
                await _send_error(
                    websocket, f"invalid_message: {exc.errors()[0]['msg']}"
                )
                continue

            try:
                if message.type is BrowserMessageType.START_LOG:
                    diag_sess = await service.start_log(sn, message)  # type: ignore[arg-type]
                    register_forwarder(diag_sess)
                elif message.type is BrowserMessageType.STOP_LOG:
                    stop_message = message
                    assert isinstance(stop_message, StopLogMessage)
                    if not await service.stop_log(sn, stop_message):
                        continue
                    task = forwarders.pop(UUID(str(stop_message.session_id)), None)
                    if task is not None:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                elif message.type is BrowserMessageType.EXEC:
                    exec_message = message
                    assert isinstance(exec_message, ExecDiagnosticMessage)
                    diag_sess = await service.exec(sn, exec_message)
                    register_forwarder(diag_sess)
                elif message.type is BrowserMessageType.CANCEL:
                    cancel_message = message
                    assert isinstance(cancel_message, CancelDiagnosticMessage)
                    await service.cancel(sn, cancel_message)
                    # Preserve the forwarder until actual terminal EOF/timeout.
            except ValueError as exc:
                await _send_error(websocket, str(exc))
    except WebSocketDisconnect:
        log.info("Diagnostics websocket disconnected: sn=%s org_id=%s", sn, org_id)
    finally:
        active_sessions = list(forwarders.items())
        forwarders.clear()
        for _, task in active_sessions:
            task.cancel()
        for session_id, _ in active_sessions:
            try:
                await service.close_session(sn, session_id)
            except Exception:
                log.exception("Failed to close diagnostics session %s", session_id)
        if active_sessions:
            await asyncio.gather(
                *(task for _, task in active_sessions),
                return_exceptions=True,
            )
