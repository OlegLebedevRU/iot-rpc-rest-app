from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID, uuid4

from pydantic import TypeAdapter

from core.config import settings
from core.redis_helper import redis_helper
from core.remote_input.schemas import CtlAck, CtlNack
from core.signals import relay

_reply = TypeAdapter(CtlAck | CtlNack)

# Revocation must not interleave with forwarding. Older agents omit lease_id,
# but their registered route must still match the active lease. Retain the
# short-lived route as a duplicate registration guard until its original TTL.
_FORWARD = """
local route = redis.call('GET', KEYS[1])
if not route then return 0 end
local channel, lease, sn = string.match(route, '^([^|]+)|([^|]*)|(.*)$')
if sn ~= ARGV[1] then return 0 end
if ARGV[2] ~= '' and ARGV[2] ~= lease then return 0 end
if lease ~= '' and redis.call('GET', KEYS[2]) ~= lease then return 0 end
return redis.call('PUBLISH', channel, ARGV[3])
"""


@dataclass(slots=True)
class PendingResult:
    result: str
    code: str | None = None
    message: str | None = None
    terminal_time_ms: int | None = None
    stream_instance_id: UUID | None = None
    state: str | None = None
    inventory: Any | None = None
    applied_deadline_ms: int | None = None
    expires_at_ms: int | None = None


@dataclass(slots=True)
class PendingCommand:
    command_id: UUID
    lease_id: UUID | None
    sn: str
    cmd_type: str
    issued_at: float
    future: asyncio.Future[PendingResult]
    timeout_sec: float


class PendingCommandRegistryProtocol(Protocol):
    async def register(
        self,
        command_id: UUID,
        lease_id: UUID | None,
        sn: str,
        cmd_type: str,
        timeout_sec: float | None = None,
    ) -> asyncio.Future[PendingResult]: ...

    async def reply(self, ack: CtlAck | CtlNack) -> bool: ...

    async def resolve(
        self,
        command_id: UUID,
        result: PendingResult,
        lease_id: UUID | None = None,
    ) -> bool: ...

    async def cancel_for_lease(
        self, lease_id: UUID, reason: str = "lease_revoked"
    ) -> int: ...


def desktop_receipt(ack: CtlAck | CtlNack) -> bool:
    return (
        isinstance(ack, CtlAck)
        and ack.result in ("renewed", "stopped")
        and ack.code == "media_channels_v1"
    )


class PendingCommandRegistry:
    """One event loop owns the futures. Only route metadata has a Redis TTL."""

    def __init__(self) -> None:
        self._pending: dict[UUID, PendingCommand] = {}
        self._by_lease: dict[UUID, set[UUID]] = {}
        self._lock = asyncio.Lock()
        self.channel: str | None = None
        self.forward = False
        self._client: object | None = None
        self._forward: Any = None

    async def listen(self) -> asyncio.Task:
        # Construct only after fork. A replacement must never inherit an inbox.
        channel = f"app1.ctl.{uuid4().hex}"
        task = await relay(redis_helper.get_client(), channel, self._receive)
        self.channel = channel
        return task

    def _receive(self, raw: str) -> None:
        self._deliver(_reply.validate_json(raw))

    def _deliver(self, ack: CtlAck | CtlNack) -> bool:
        cmd = self._pending.get(ack.command_id)
        if (
            not cmd
            or cmd.sn != ack.sn
            or (cmd.cmd_type == "desktop_checkpoint") != desktop_receipt(ack)
            or (desktop_receipt(ack) and ack.lease_id is None)
            or (ack.lease_id is not None and ack.lease_id != cmd.lease_id)
        ):
            return False
        if isinstance(ack, CtlNack) or ack.result == "nack":
            result = PendingResult(
                "nack",
                str(ack.code or "unknown_error"),
                ack.message or "",
                ack.terminal_time_ms,
            )
        else:
            result = PendingResult(
                ack.result,
                terminal_time_ms=ack.terminal_time_ms,
                stream_instance_id=ack.stream_instance_id,
                state=ack.state,
                inventory=ack.inventory,
                applied_deadline_ms=ack.applied_deadline_ms,
                expires_at_ms=ack.expires_at_ms,
            )
        return self._finish(cmd, result)

    async def reply(self, ack: CtlAck | CtlNack) -> bool:
        if not self.forward:
            return self._deliver(ack)
        client = redis_helper.get_client()
        key = f"l4d:lease:active:{ack.sn}"
        if desktop_receipt(ack):
            if ack.lease_id is None:
                return False
            key += ":desktop"
        if self._client is not client:
            self._forward = client.register_script(_FORWARD)
            self._client = client
        return bool(
            await self._forward(
                keys=[f"app1:ctl:{ack.command_id}", key],
                args=[
                    ack.sn,
                    str(ack.lease_id or ""),
                    ack.model_dump_json(exclude_none=True),
                ],
            )
        )

    async def register(
        self,
        command_id: UUID,
        lease_id: UUID | None,
        sn: str,
        cmd_type: str,
        timeout_sec: float | None = None,
    ) -> asyncio.Future[PendingResult]:
        async with self._lock:
            if command_id in self._pending:
                raise RuntimeError("Duplicate pending command")
            if len(self._pending) >= settings.remote_input.pending_max_total:
                raise RuntimeError("Max total pending commands limit exceeded")
            if (
                lease_id is not None
                and len(self._by_lease.get(lease_id, ()))
                >= settings.remote_input.pending_max_per_lease
            ):
                raise RuntimeError("Max pending commands limit per lease exceeded")

            timeout = (
                timeout_sec
                if timeout_sec is not None
                else settings.remote_input.click_ack_timeout_ms / 1000
            )
            loop = asyncio.get_running_loop()
            future: asyncio.Future[PendingResult] = loop.create_future()
            cmd = PendingCommand(
                command_id, lease_id, sn, cmd_type, time.monotonic(), future, timeout
            )
            self._pending[command_id] = cmd
            if lease_id is not None:
                self._by_lease.setdefault(lease_id, set()).add(command_id)
        try:
            if self.channel:
                registered = await redis_helper.get_client().set(
                    f"app1:ctl:{command_id}",
                    f"{self.channel}|{lease_id or ''}|{sn}",
                    nx=True,
                    px=max(1, math.ceil(timeout * 1000)),
                )
                if not registered:
                    raise RuntimeError("Duplicate pending command route")
                if future.done() or time.monotonic() - cmd.issued_at >= timeout:
                    raise RuntimeError("Pending registration expired")
        except BaseException:
            self._discard(cmd)
            raise
        # No periodic scan and no task or connection per command. An exception
        # while publishing can leave the future without a consumer.
        timer = loop.call_later(
            max(0, timeout - (time.monotonic() - cmd.issued_at)), self._timeout, cmd
        )

        def done(_: asyncio.Future) -> None:
            timer.cancel()
            self._discard(cmd)

        future.add_done_callback(done)
        return future

    def _discard(self, cmd: PendingCommand) -> None:
        if self._pending.get(cmd.command_id) is cmd:
            del self._pending[cmd.command_id]
            if cmd.lease_id is not None:
                ids = self._by_lease[cmd.lease_id]
                ids.remove(cmd.command_id)
                if not ids:
                    del self._by_lease[cmd.lease_id]

    def _timeout(self, cmd: PendingCommand) -> None:
        self._discard(cmd)
        if not cmd.future.done():
            cmd.future.set_exception(TimeoutError())
            cmd.future.exception()  # Mark retrieved even when publication failed.

    def _finish(self, cmd: PendingCommand, result: PendingResult) -> bool:
        self._discard(cmd)
        if cmd.future.done():
            return False
        if time.monotonic() - cmd.issued_at >= cmd.timeout_sec:
            self._timeout(cmd)
            return False
        cmd.future.set_result(result)
        return True

    async def resolve(
        self, command_id: UUID, result: PendingResult, lease_id: UUID | None = None
    ) -> bool:
        cmd = self._pending.get(command_id)
        if not cmd or (lease_id is not None and lease_id != cmd.lease_id):
            return False
        return self._finish(cmd, result)

    async def cancel_for_lease(
        self, lease_id: UUID, reason: str = "lease_revoked"
    ) -> int:
        commands = [self._pending[key] for key in self._by_lease.get(lease_id, ())]
        for cmd in commands:
            self._finish(
                cmd, PendingResult("unconfirmed", reason, f"Cancelled: {reason}")
            )
        return len(commands)


pending_registry = PendingCommandRegistry()
