from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from core.diagnostics.schemas import (
    BackendErrorMessage,
    BackendStatusMessage,
    DeviceOutputEnvelope,
    DiagnosticSessionKind,
    output_to_backend_message,
)
from core.logging_config import setup_module_logger
from core.redis_helper import redis_helper
from core.remote_input.leases import slot
from core.signals import relay

log = setup_module_logger(__name__, "diagnostics.log")


@dataclass(slots=True)
class DiagnosticSession:
    sn: str
    session_id: UUID | str
    kind: DiagnosticSessionKind
    ttl_sec: int
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=128))
    command_id: str | None = None
    stream: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    closing: bool = False
    overflowed: bool = False
    bytes_sent: int = 0
    seen_seqs: set[int] = field(default_factory=set)

    @property
    def expires_at(self) -> datetime:
        return self.created_at + timedelta(seconds=self.ttl_sec)

    def is_expired(self, now: datetime | None = None) -> bool:
        return (now or datetime.now(UTC)) >= self.expires_at


class DiagnosticsSessionRegistry:
    def __init__(self) -> None:
        self._sessions: dict[tuple[str, str], DiagnosticSession] = {}
        self._lock = asyncio.Lock()

    @staticmethod
    def _key(sn: str, session_id: UUID | str) -> tuple[str, str]:
        return sn, str(session_id)

    async def register(self, session: DiagnosticSession) -> DiagnosticSession:
        async with self._lock:
            self._sessions[self._key(session.sn, session.session_id)] = session
        await session.queue.put(
            BackendStatusMessage(session_id=session.session_id, status="started")
        )
        return session

    async def get(self, sn: str, session_id: UUID | str) -> DiagnosticSession | None:
        async with self._lock:
            session = self._sessions.get(self._key(sn, session_id))
            if session is None:
                return None
            if session.closing or session.is_expired():
                return None
            return session

    async def mark_closing(
        self, sn: str, session_id: UUID | str
    ) -> DiagnosticSession | None:
        async with self._lock:
            session = self._sessions.get(self._key(sn, session_id))
            if session is None or session.closing:
                return None
            session.closing = True
            return session

    async def remove(self, sn: str, session_id: UUID | str) -> DiagnosticSession | None:
        async with self._lock:
            return self._sessions.pop(self._key(sn, session_id), None)

    async def remove_all_for_sn(self, sn: str) -> list[DiagnosticSession]:
        async with self._lock:
            removed: list[DiagnosticSession] = []
            for key, session in list(self._sessions.items()):
                if key[0] == sn:
                    removed.append(self._sessions.pop(key))
            return removed

    async def route_output(self, sn: str, envelope: DeviceOutputEnvelope) -> bool:
        return self._deliver(sn, envelope)

    def _deliver(self, sn: str, envelope: DeviceOutputEnvelope) -> bool:
        # A closing command can still emit its final EOF.
        session = self._sessions.get(self._key(sn, envelope.session_id))
        if session is None or session.overflowed or session.is_expired():
            return False
        if envelope.seq in session.seen_seqs:
            return True
        if session.queue.full() or len(session.seen_seqs) >= 65536:
            session.overflowed = True
            while not session.queue.empty():
                session.queue.get_nowait()
                session.queue.task_done()
            session.queue.put_nowait(
                BackendErrorMessage(
                    session_id=UUID(str(session.session_id)), error="output_overflow"
                )
            )
            return False
        session.seen_seqs.add(envelope.seq)
        session.bytes_sent += len(envelope.data.encode("utf-8"))
        session.queue.put_nowait(output_to_backend_message(sn, envelope))
        return True

    async def cleanup_expired(self) -> list[DiagnosticSession]:
        now = datetime.now(UTC)
        async with self._lock:
            expired_keys = [
                key
                for key, session in self._sessions.items()
                if session.is_expired(now)
            ]
            return [self._sessions.pop(key) for key in expired_keys]

    async def list_active(self) -> list[DiagnosticSession]:
        async with self._lock:
            return [
                session
                for session in self._sessions.values()
                if not session.closing
                and not session.overflowed
                and not session.is_expired()
            ]


# Protect the route and PUB/SUB delivery in the same Redis operation. Closing
# prevents further RPC grants but still permits final output after cancellation.
_FORWARD = """
local route = redis.call('GET', KEYS[1])
if not route then return 0 end
local name = string.gsub(route, ':closing$', '')
local owner, channel = string.match(name, '^([^:]+):(app1%.console%.%x+)$')
if not owner or redis.call('GET', KEYS[2]) ~= owner then return 0 end
return redis.call('PUBLISH', channel, ARGV[1])
"""
_RETIRE = """
local route = redis.call('GET', KEYS[1])
if route ~= ARGV[1] and route ~= ARGV[1]..':closing' then return 0 end
redis.call('SET', KEYS[1], ARGV[2], 'KEEPTTL')
return 1
"""


def _route(sn: str, session_id: UUID | str) -> str:
    return f"l4d:diag:{sn}:{session_id}"


def _keys(sn: str, session_id: UUID | str) -> list[str]:
    return [_route(sn, session_id), f"l4d:lease:active:{slot(sn, 'console')}"]


async def can_dispatch(sn: str, session_id: str) -> bool:
    route, active = await redis_helper.get_client().mget(_keys(sn, session_id))
    return bool(
        active
        and isinstance(route, str)
        and route.startswith(f"{active}:app1.console.")
        and not route.endswith(":closing")
    )


class ConsoleInbox(DiagnosticsSessionRegistry):
    """One bounded inbox per accepted WebSocket, no reconstruction of queues."""

    def __init__(self, sn: str, lease_id: UUID) -> None:
        super().__init__()
        self.sn = sn
        self.lease_id = str(lease_id)
        self.channel = f"app1.console.{uuid4().hex}"
        self._retire = redis_helper.get_client().register_script(_RETIRE)
        self.owner = f"{self.lease_id}:{self.channel}"

    async def listen(self) -> asyncio.Task:
        return await relay(redis_helper.get_client(), self.channel, self.receive)

    def receive(self, raw: str) -> None:
        self._deliver(self.sn, DeviceOutputEnvelope.model_validate_json(raw))

    async def register(self, session: DiagnosticSession) -> DiagnosticSession:
        if session.sn != self.sn or len(self._sessions) >= 16:
            raise ValueError("console_session_limit")
        # Keep the reservation through the terminal deadline, even after EOF.
        # Late output must never reach a reused browser-provided session ID.
        if not await redis_helper.get_client().set(
            _route(self.sn, session.session_id),
            self.owner,
            nx=True,
            ex=session.ttl_sec + 5,
        ):
            raise ValueError("console_session_conflict")
        return await super().register(session)

    async def mark_closing(
        self, sn: str, session_id: UUID | str
    ) -> DiagnosticSession | None:
        session = await super().mark_closing(sn, session_id)
        if session is not None:
            await self._retire(
                keys=[_route(sn, session_id)],
                args=[self.owner, self.owner + ":closing"],
            )
        return session

    async def remove(self, sn: str, session_id: UUID | str) -> DiagnosticSession | None:
        session = await super().remove(sn, session_id)
        if session is not None:
            await self._retire(
                keys=[_route(sn, session_id)], args=[self.owner, "closed"]
            )
        return session


class OutputRouter(DiagnosticsSessionRegistry):
    _client = None

    async def route_output(self, sn: str, envelope: DeviceOutputEnvelope) -> bool:
        client = redis_helper.get_client()
        if self._client is not client:
            self._forward = client.register_script(_FORWARD)
            self._client = client
        return bool(
            await self._forward(
                keys=_keys(sn, envelope.session_id), args=[envelope.model_dump_json()]
            )
        )


registry = OutputRouter()
