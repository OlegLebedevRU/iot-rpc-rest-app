from __future__ import annotations

from math import ceil
from typing import Protocol
from uuid import UUID, uuid4

from core.diagnostics.commands import is_known_command
from core.diagnostics.schemas import (
    BackendErrorMessage,
    BackendStatusMessage,
    CancelDiagnosticMessage,
    DiagnosticRpcTask,
    DiagnosticSessionKind,
    ExecDiagnosticMessage,
    StartLogMessage,
    StopLogMessage,
    build_cancel_task,
    build_exec_task,
    build_start_log_task,
    build_stop_log_task,
)
from core.diagnostics.sessions import DiagnosticSession, DiagnosticsSessionRegistry
from core.models import db_helper
from core.schemas.device_tasks import TaskCreate
from core.services.device_tasks import DeviceTasksService


class DiagnosticTaskSender(Protocol):
    async def send(self, sn: str, task: DiagnosticRpcTask) -> None: ...


class NoopDiagnosticTaskSender:
    async def send(self, sn: str, task: DiagnosticRpcTask) -> None:
        return None


class DeviceTaskDiagnosticTaskSender:
    def __init__(self, org_id: int, device_id: int) -> None:
        self.org_id = org_id
        self.device_id = device_id

    async def send(self, sn: str, task: DiagnosticRpcTask) -> None:
        (item,) = task.payload.dt
        ttl_sec = int(getattr(item, "ttl_sec", None) or 60)
        request = TaskCreate(
            device_id=self.device_id,
            priority=0,
            method_code=task.method_code,
            ext_task_id=f"diag:{UUID(str(item.session_id)).hex[:8]}:{task.method_code}",
            ttl=max(1, ceil(ttl_sec / 60)),
            payload=task.payload.model_dump(mode="json"),
        )
        async with db_helper.session_factory() as session:
            await DeviceTasksService(session, self.org_id).create_console(
                sn, request, ttl_sec
            )


class DiagnosticService:
    def __init__(
        self,
        registry: DiagnosticsSessionRegistry,
        task_sender: DiagnosticTaskSender | None = None,
    ) -> None:
        self.registry = registry
        self.task_sender = task_sender or NoopDiagnosticTaskSender()

    async def _dispatch(
        self, session: DiagnosticSession, task: DiagnosticRpcTask
    ) -> DiagnosticSession:
        # Install the output route before publishing. Failed dispatch cannot
        # leave an unconsumed local queue or enable a subsequent command replay.
        await self.registry.register(session)
        try:
            await self.task_sender.send(session.sn, task)
        except BaseException:
            await self.registry.remove(session.sn, session.session_id)
            raise
        return session

    async def start_log(self, sn: str, message: StartLogMessage) -> DiagnosticSession:
        session = DiagnosticSession(
            sn=sn,
            session_id=uuid4(),
            kind=DiagnosticSessionKind.LIVE_LOG,
            ttl_sec=message.ttl_sec,
            stream=message.stream,
        )
        return await self._dispatch(
            session,
            build_start_log_task(
                session_id=UUID(str(session.session_id)),
                sn=sn,
                level=message.level,
                stream=message.stream,
                ttl_sec=message.ttl_sec,
                max_rate_bps=message.max_rate_bps,
            ),
        )

    async def stop_log(self, sn: str, message: StopLogMessage) -> bool:
        current = await self.registry.get(sn, message.session_id)
        if current is None or current.kind is not DiagnosticSessionKind.LIVE_LOG:
            return False
        session = await self.registry.mark_closing(sn, message.session_id)
        if session is None:
            return False
        await self.task_sender.send(
            sn,
            build_stop_log_task(
                session_id=UUID(str(message.session_id)), stream=message.stream
            ),
        )
        await self.registry.remove(sn, message.session_id)
        return True

    async def exec(self, sn: str, message: ExecDiagnosticMessage) -> DiagnosticSession:
        if not is_known_command(message.command_id):
            raise ValueError(f"unknown diagnostic command_id: {message.command_id}")

        session_id = (
            UUID(str(message.session_id)) if message.session_id is not None else uuid4()
        )
        session = DiagnosticSession(
            sn=sn,
            session_id=session_id,
            kind=DiagnosticSessionKind.EXEC,
            ttl_sec=message.ttl_sec,
            command_id=message.command_id,
        )
        return await self._dispatch(
            session,
            build_exec_task(
                session_id=UUID(str(session.session_id)),
                sn=sn,
                command_id=message.command_id,
                command_line=message.command_line,
                shell=message.shell,
                args=message.args,
                ttl_sec=message.ttl_sec,
                max_output_bytes=message.max_output_bytes,
            ),
        )

    async def cancel(self, sn: str, message: CancelDiagnosticMessage) -> bool:
        current = await self.registry.get(sn, message.session_id)
        if current is None or current.kind is not DiagnosticSessionKind.EXEC:
            return False
        session = await self.registry.mark_closing(sn, message.session_id)
        if session is None:
            return False
        await self.task_sender.send(
            sn,
            build_cancel_task(
                session_id=UUID(str(message.session_id)), reason=message.reason
            ),
        )
        # Dispatch is not terminal cleanup. Keep the stream consumer until EOF
        # or the existing session deadline so the browser can observe completion.
        return True

    async def close_session(
        self,
        sn: str,
        session_id: UUID,
        reason: str = "browser_closed",
    ) -> bool:
        session = await self.registry.mark_closing(sn, session_id)
        if session is None:
            return False

        if session.kind is DiagnosticSessionKind.LIVE_LOG:
            await self.task_sender.send(
                sn,
                build_stop_log_task(
                    session_id=UUID(str(session.session_id)),
                    stream=session.stream or "esp32-log",
                ),
            )
        elif session.kind is DiagnosticSessionKind.EXEC:
            await self.task_sender.send(
                sn,
                build_cancel_task(
                    session_id=UUID(str(session.session_id)), reason=reason
                ),
            )

        await self.registry.remove(sn, session_id)
        return True

    async def emit_status(self, session: DiagnosticSession, status: str) -> None:
        await session.queue.put(
            BackendStatusMessage(
                session_id=UUID(str(session.session_id)), status=status
            )
        )

    async def emit_error(
        self,
        session: DiagnosticSession | None,
        error: str,
    ) -> None:
        if session is not None:
            await session.queue.put(
                BackendErrorMessage(
                    session_id=UUID(str(session.session_id)), error=error
                )
            )
