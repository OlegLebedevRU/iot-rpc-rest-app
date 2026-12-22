from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, cast
from uuid import UUID, uuid4

from redis.exceptions import (
    ConnectionError as RedisConnectionError,
)
from redis.exceptions import (
    TimeoutError as RedisTimeoutError,
)
from redis.exceptions import (
    WatchError,
)
from redis.typing import EncodableT, FieldT

from core.config import settings
from core.logging_config import setup_module_logger
from core.redis_helper import redis_helper
from core.remote_input.publisher import send_ctl_command
from core.remote_input.schemas import LeaseScope, StreamStopCommand
from core.signals import relay

log = setup_module_logger(__name__, "remote_input.log")


def mask_user_id(user_id: str) -> str:
    if not user_id:
        return "***"
    if len(user_id) <= 4:
        return user_id[0] + "***" if len(user_id) > 1 else "***"
    return f"{user_id[:2]}***{user_id[-2:]}"


@dataclass(slots=True)
class Lease:
    lease_id: UUID
    org_id: int
    device_id: int
    sn: str
    owner_user_id: str
    owner_role: str
    scope: LeaseScope = "input"
    owner_session_id: str = ""
    selected_desktop_id: str | None = None
    selected_session_id: int | None = None
    stream_instance_id: UUID | None = None
    stream_mode: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    expires_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    last_keepalive_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    revoked_reason: str | None = None
    ws_connected: bool = False
    ws_disconnected_at: datetime | None = None
    listeners: list[asyncio.Queue[str]] = field(default_factory=list)
    selected_camera_id: str | None = None
    ttl_sec: int = 60
    stream_state: str | None = None
    stream_profile: str = "default"
    stream_contract_version: int = 1
    # Derived from the same Redis snapshot. Never serialized as lease authority.
    camera_scoped: bool | None = None
    media_channel: str = "exclusive"

    @property
    def slot(self) -> str:
        return slot(self.sn, self.media_channel)

    @property
    def issued_at(self) -> datetime:
        return self.created_at

    @property
    def heartbeat_at(self) -> datetime:
        return self.last_keepalive_at

    def is_active(self, now: datetime | None = None) -> bool:
        if self.revoked_reason is not None:
            return False
        return (now or datetime.now(UTC)) < self.expires_at

    def is_expired(self, now: datetime | None = None) -> bool:
        return (now or datetime.now(UTC)) >= self.expires_at


class LeaseConflictError(Exception):
    def __init__(self, active_lease: Lease) -> None:
        self.active_lease = active_lease
        self.code = "lease_taken"
        self.owner_role = active_lease.owner_role
        self.owner_user_id_masked = mask_user_id(active_lease.owner_user_id)
        self.scope = active_lease.scope
        self.expires_at = active_lease.expires_at.isoformat()
        super().__init__(
            f"Lease busy on sn={active_lease.sn} by owner={active_lease.owner_user_id} (masked: {self.owner_user_id_masked}) scope={self.scope} expires_at={self.expires_at}"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "owner_role": self.owner_role,
            "owner_user_id_masked": self.owner_user_id_masked,
            "scope": self.scope,
            "expires_at": self.expires_at,
        }


FILES_DRAIN_GUARD_SECONDS = 5


def lease_blocks_acquire(lease: Lease, now: datetime) -> bool:
    # A files worker may still be finishing I/O after release. Keep the shared
    # slot until its last authorised deadline plus watchdog/commit guard.
    if lease.scope == "files":
        if lease.stream_state == "fm_stopped" and lease.revoked_reason:
            return False
        return now < lease.expires_at + timedelta(seconds=FILES_DRAIN_GUARD_SECONDS)
    return lease.is_active(now)


def slot(sn: str, channel: str) -> str:
    if sn.endswith((":desktop", ":console")):
        raise ValueError("reserved channel suffix")
    return f"{sn}:{channel}" if channel in ("desktop", "console") else sn


def reservation_slots(
    sn: str, scope: LeaseScope, channel: str
) -> tuple[str, str, list[str]]:
    if scope == "console":
        channel = "console"
    elif channel == "console":
        raise ValueError("reserved console channel")
    key = slot(sn, channel)
    siblings = [slot(sn, name) for name in ("exclusive", "desktop", "console")]
    siblings.remove(key)
    return channel, key, siblings


def check_channel(existing: Lease, scope: LeaseScope, channel: str) -> None:
    if scope == "console":
        # Never hand the first tab's release authority to a second tab.
        raise LeaseConflictError(existing)
    require_compatible_scope(existing, scope)
    if existing.media_channel != channel:
        raise LeaseConflictError(existing)


def check_sibling(
    other: Lease | None,
    channel: str,
    scope: LeaseScope,
    org: int,
    device: int,
    owner: str,
    session: str,
) -> None:
    if other is None or not lease_blocks_acquire(other, datetime.now(UTC)):
        return
    if not (
        (
            (
                scope == other.scope == "stream"
                and {channel, other.media_channel} == {"camera", "desktop"}
            )
            or (scope == "console" and other.scope in ("stream", "input"))
            or (
                other.scope == "console"
                and other.media_channel == "console"
                and scope in ("stream", "input")
            )
        )
        and session
        and owner
        and owner != "unknown"
        and (org, device, owner, session)
        == (other.org_id, other.device_id, other.owner_user_id, other.owner_session_id)
    ):
        raise LeaseConflictError(other)


def require_compatible_scope(lease: Lease, scope: LeaseScope) -> None:
    if "console" in (lease.scope, scope):
        if lease.scope != scope:
            raise LeaseConflictError(lease)
        return
    if lease.media_channel != "exclusive" and scope != "stream":
        raise LeaseConflictError(lease)
    if (lease.scope == "files" or scope == "files") and lease.scope != scope:
        raise LeaseConflictError(lease)


class LeaseRegistryProtocol(Protocol):
    async def save_stream(self, lease: Lease, expected_stream: UUID | None) -> bool: ...
    async def acquire(
        self,
        org_id: int,
        device_id: int,
        sn: str,
        owner_user_id: str,
        owner_role: str,
        ttl_sec: int,
        scope: LeaseScope = "input",
        owner_session_id: str = "",
        media_channel: str = "exclusive",
    ) -> Lease: ...

    async def confirm_files_stopped(self, lease_id: UUID) -> bool: ...

    async def touch(self, lease_id: UUID, ttl_sec: int) -> Lease | None: ...

    async def upgrade_scope(
        self, lease_id: UUID, new_scope: LeaseScope
    ) -> Lease | None: ...

    async def revoke(
        self, lease_id: UUID, reason: str = "released"
    ) -> Lease | None: ...

    async def revoke_by_owner(
        self,
        owner_user_id: str,
        owner_session_id: str | None = None,
        reason: str = "owner_logout",
    ) -> list[Lease]: ...

    async def get(self, lease_id: UUID) -> Lease | None: ...

    async def get_active(self, sn: str, channel: str = "exclusive") -> Lease | None: ...

    async def get_active_by_sn(self, sn: str) -> Lease | None: ...

    async def cleanup_expired(self) -> list[tuple[Lease, str]]: ...

    async def subscribe_revocation(
        self, lease_id: UUID
    ) -> asyncio.Queue[str] | None: ...

    async def unsubscribe_revocation(
        self, lease_id: UUID, queue: asyncio.Queue[str]
    ) -> None: ...

    async def mark_ws_connected(self, lease_id: UUID) -> bool: ...

    async def mark_ws_disconnected(self, lease_id: UUID) -> None: ...


def _notify(queues: list[asyncio.Queue[str]], reason: str) -> None:
    for queue in queues:
        if not queue.full():
            queue.put_nowait(reason)


async def _after_revoke(
    lease: Lease, reason: str, listeners: list[asyncio.Queue[str]]
) -> None:
    _notify(listeners, reason)
    if lease.scope == "console":
        return
    # Side effects for revoked lease
    from core.remote_input.video_control import video_control

    await video_control.stop_for_lease(lease, send_ctl_command, reason)
    if (
        lease.scope in ("stream", "input")
        and lease.stream_instance_id is not None
        and lease.stream_contract_version == 1
    ):
        try:
            now_ms = int(time.time() * 1000)
            stop_cmd = StreamStopCommand(
                command_id=uuid4(),
                lease_id=lease.lease_id,
                sn=lease.sn,
                stream_instance_id=lease.stream_instance_id,
                issued_at_ms=now_ms,
                expires_at_ms=now_ms + 5000,
            )
            await send_ctl_command(lease.sn, stop_cmd, ttl_ms=5000)
            log.info(
                "Sent stream_stop on revoke: lease_id=%s sn=%s instance=%s",
                lease.lease_id,
                lease.sn,
                lease.stream_instance_id,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("Failed to publish stream_stop on lease revoke: %s", exc)


class LeaseRegistry:
    def __init__(self) -> None:
        self._leases_by_id: dict[UUID, Lease] = {}
        self._active_by_sn: dict[str, UUID] = {}
        self._active_ws_leases: set[UUID] = set()
        self._lock = asyncio.Lock()

    async def save_stream(self, lease: Lease, expected_stream: UUID | None) -> bool:
        async with self._lock:
            current = self._leases_by_id.get(lease.lease_id)
            if current is None or not current.is_active():
                return False
            if current is not lease and current.stream_instance_id != expected_stream:
                return False
            self._leases_by_id[lease.lease_id] = lease
            return True

    async def acquire(
        self,
        org_id: int,
        device_id: int,
        sn: str,
        owner_user_id: str,
        owner_role: str,
        ttl_sec: int,
        scope: LeaseScope = "input",
        owner_session_id: str = "",
        media_channel: str = "exclusive",
    ) -> Lease:
        now = datetime.now(UTC)
        async with self._lock:
            media_channel, key, siblings = reservation_slots(sn, scope, media_channel)
            for sibling in siblings:
                other_id = self._active_by_sn.get(sibling)
                if other_id:
                    check_sibling(
                        self._leases_by_id.get(other_id),
                        media_channel,
                        scope,
                        org_id,
                        device_id,
                        owner_user_id,
                        owner_session_id,
                    )
            existing_id = self._active_by_sn.get(key)
            if existing_id is not None:
                existing = self._leases_by_id.get(existing_id)
                if existing is not None and lease_blocks_acquire(existing, now):
                    same_user = (
                        existing.owner_user_id == owner_user_id
                        and existing.org_id == org_id
                        and existing.device_id == device_id
                    )
                    same_session = existing.owner_session_id == owner_session_id
                    if same_user and same_session:
                        check_channel(existing, scope, media_channel)
                        if not existing.is_active(now) or existing.scope == "files":
                            raise LeaseConflictError(existing)
                        # Idempotent re-acquire
                        existing.ttl_sec = ttl_sec
                        if existing.scope == scope:
                            existing.last_keepalive_at = now
                            existing.expires_at = now + timedelta(seconds=ttl_sec)
                            if existing.stream_mode is None and scope in (
                                "stream",
                                "input",
                            ):
                                existing.stream_mode = "desktop"
                            return existing
                        else:
                            # Upgrade scope
                            existing.scope = scope
                            existing.last_keepalive_at = now
                            existing.expires_at = now + timedelta(seconds=ttl_sec)
                            if existing.stream_mode is None and scope in (
                                "stream",
                                "input",
                            ):
                                existing.stream_mode = "desktop"
                            return existing
                    else:
                        raise LeaseConflictError(existing)
                # If expired/revoked, remove stale mapping
                self._active_by_sn.pop(key, None)

            lease_id = uuid4()
            expires_at = now + timedelta(seconds=ttl_sec)
            stream_mode = "desktop" if scope in ("stream", "input") else None
            lease = Lease(
                lease_id=lease_id,
                org_id=org_id,
                device_id=device_id,
                sn=sn,
                owner_user_id=owner_user_id,
                owner_role=owner_role,
                scope=scope,
                owner_session_id=owner_session_id,
                media_channel=media_channel,
                stream_mode=stream_mode,
                created_at=now,
                expires_at=expires_at,
                last_keepalive_at=now,
                ttl_sec=ttl_sec,
            )
            self._leases_by_id[lease_id] = lease
            self._active_by_sn[key] = lease_id

        log.info(
            "Lease acquired: lease_id=%s sn=%s device_id=%s org_id=%s owner=%s scope=%s expires_at=%s",
            lease.lease_id,
            sn,
            device_id,
            org_id,
            owner_user_id,
            scope,
            lease.expires_at.isoformat(),
        )
        return lease

    async def confirm_files_stopped(self, lease_id: UUID) -> bool:
        async with self._lock:
            lease = self._leases_by_id.get(lease_id)
            if lease is None or lease.scope != "files" or not lease.revoked_reason:
                return False
            lease.stream_state = "fm_stopped"
            if self._active_by_sn.get(lease.slot) == lease_id:
                self._active_by_sn.pop(lease.slot, None)
            return True

    async def touch(self, lease_id: UUID, ttl_sec: int) -> Lease | None:
        now = datetime.now(UTC)
        async with self._lock:
            lease = self._leases_by_id.get(lease_id)
            if lease is None or not lease.is_active(now):
                return None
            lease.last_keepalive_at = now
            lease.expires_at = now + timedelta(seconds=ttl_sec)
            lease.ttl_sec = ttl_sec
            return lease

    async def upgrade_scope(
        self, lease_id: UUID, new_scope: LeaseScope
    ) -> Lease | None:
        now = datetime.now(UTC)
        async with self._lock:
            lease = self._leases_by_id.get(lease_id)
            if lease is None or not lease.is_active(now):
                return None
            require_compatible_scope(lease, new_scope)
            lease.scope = new_scope
            if lease.stream_mode is None and new_scope in ("stream", "input"):
                lease.stream_mode = "desktop"
            return lease

    async def revoke(self, lease_id: UUID, reason: str = "released") -> Lease | None:
        async with self._lock:
            lease = self._leases_by_id.get(lease_id)
            if lease is None:
                return None
            if lease.revoked_reason is not None:
                return lease
            lease.revoked_reason = reason
            if (
                self._active_by_sn.get(lease.slot) == lease_id
                and lease.scope != "files"
            ):
                self._active_by_sn.pop(lease.slot, None)
            self._active_ws_leases.discard(lease_id)
            listeners = list(lease.listeners)

        await _after_revoke(lease, reason, listeners)
        log.info(
            "Lease revoked: lease_id=%s sn=%s scope=%s reason=%s",
            lease_id,
            lease.sn,
            lease.scope,
            reason,
        )
        return lease

    async def revoke_by_owner(
        self,
        owner_user_id: str,
        owner_session_id: str | None = None,
        reason: str = "owner_logout",
    ) -> list[Lease]:
        leases_to_revoke: list[UUID] = []
        async with self._lock:
            for lease_id in list(self._active_by_sn.values()):
                lease_item = self._leases_by_id.get(lease_id)
                if (
                    lease_item
                    and lease_item.is_active()
                    and lease_item.owner_user_id == owner_user_id
                    and (
                        owner_session_id is None
                        or lease_item.owner_session_id == owner_session_id
                    )
                ):
                    leases_to_revoke.append(lease_id)

        revoked: list[Lease] = []
        for lid in leases_to_revoke:
            rev_l = await self.revoke(lid, reason=reason)
            if rev_l:
                revoked.append(rev_l)
        return revoked

    async def get(self, lease_id: UUID) -> Lease | None:
        async with self._lock:
            return self._leases_by_id.get(lease_id)

    async def get_active(self, sn: str, channel: str = "exclusive") -> Lease | None:
        now = datetime.now(UTC)
        async with self._lock:
            lease_id = self._active_by_sn.get(slot(sn, channel))
            if lease_id is None:
                return None
            lease = self._leases_by_id.get(lease_id)
            if lease is None or not lease_blocks_acquire(lease, now):
                return None
            return lease

    async def get_active_by_sn(self, sn: str) -> Lease | None:
        return await self.get_active(sn)

    async def cleanup_expired(self) -> list[tuple[Lease, str]]:
        now = datetime.now(UTC)
        grace_sec = settings.remote_input.ws_disconnect_grace_sec
        expired_ids: list[tuple[UUID, str]] = []

        async with self._lock:
            for sn, lease_id in list(self._active_by_sn.items()):
                lease = self._leases_by_id.get(lease_id)
                if lease is None:
                    self._active_by_sn.pop(sn, None)
                    continue

                if lease.is_expired(now):
                    expired_ids.append((lease_id, "expired"))
                elif (
                    lease.ws_disconnected_at is not None
                    and not lease.ws_connected
                    and not (
                        lease.scope in ("stream", "input")
                        and lease.stream_instance_id is not None
                    )
                    and (now - lease.ws_disconnected_at).total_seconds() >= grace_sec
                ):
                    expired_ids.append((lease_id, "ws_disconnect_timeout"))

        expired: list[tuple[Lease, str]] = []
        for lid, reason in expired_ids:
            revoked_lease = await self.revoke(lid, reason=reason)
            if revoked_lease:
                expired.append((revoked_lease, reason))

        return expired

    async def subscribe_revocation(self, lease_id: UUID) -> asyncio.Queue[str] | None:
        async with self._lock:
            lease = self._leases_by_id.get(lease_id)
            if lease is None:
                return None
            q: asyncio.Queue[str] = asyncio.Queue()
            lease.listeners.append(q)
            return q

    async def unsubscribe_revocation(
        self, lease_id: UUID, queue: asyncio.Queue[str]
    ) -> None:
        async with self._lock:
            lease = self._leases_by_id.get(lease_id)
            if lease is not None and queue in lease.listeners:
                lease.listeners.remove(queue)

    async def mark_ws_connected(self, lease_id: UUID) -> bool:
        async with self._lock:
            if lease_id in self._active_ws_leases:
                return False
            lease = self._leases_by_id.get(lease_id)
            if lease is None:
                return False
            lease.ws_connected = True
            lease.ws_disconnected_at = None
            self._active_ws_leases.add(lease_id)
            return True

    async def mark_ws_disconnected(self, lease_id: UUID) -> None:
        now = datetime.now(UTC)
        async with self._lock:
            lease = self._leases_by_id.get(lease_id)
            if lease is not None:
                if lease.scope == "input" and lease.stream_instance_id:
                    lease.scope = "stream"
                lease.ws_connected = False
                lease.ws_disconnected_at = now
            self._active_ws_leases.discard(lease_id)


def _lease_to_dict(lease: Lease) -> dict[str, str]:
    return {
        "lease_id": str(lease.lease_id),
        "org_id": str(lease.org_id),
        "device_id": str(lease.device_id),
        "sn": lease.sn,
        "media_channel": lease.media_channel,
        "owner_user_id": lease.owner_user_id,
        "owner_role": lease.owner_role,
        "scope": str(lease.scope),
        "owner_session_id": lease.owner_session_id or "",
        "selected_desktop_id": lease.selected_desktop_id or "",
        "selected_session_id": (
            str(lease.selected_session_id)
            if lease.selected_session_id is not None
            else ""
        ),
        "stream_instance_id": (
            str(lease.stream_instance_id)
            if lease.stream_instance_id is not None
            else ""
        ),
        "stream_mode": lease.stream_mode or "",
        "created_at": lease.created_at.isoformat(),
        "expires_at": lease.expires_at.isoformat(),
        "last_keepalive_at": lease.last_keepalive_at.isoformat(),
        "revoked_reason": lease.revoked_reason or "",
        "ws_connected": "1" if lease.ws_connected else "0",
        "ws_disconnected_at": (
            lease.ws_disconnected_at.isoformat() if lease.ws_disconnected_at else ""
        ),
        "selected_camera_id": lease.selected_camera_id or "",
        "ttl_sec": str(lease.ttl_sec),
        "stream_state": lease.stream_state or "",
        "stream_profile": lease.stream_profile,
        "stream_contract_version": str(lease.stream_contract_version),
    }


def _dict_to_lease(
    d: dict[str, str], listeners: list[asyncio.Queue[str]] | None = None
) -> Lease:
    return Lease(
        lease_id=UUID(d["lease_id"]),
        org_id=int(d["org_id"]),
        device_id=int(d["device_id"]),
        sn=d["sn"],
        media_channel=d.get("media_channel", "exclusive"),
        owner_user_id=d["owner_user_id"],
        owner_role=d["owner_role"],
        scope=d.get("scope", "input"),  # type: ignore
        owner_session_id=d.get("owner_session_id", ""),
        selected_desktop_id=d.get("selected_desktop_id") or None,
        selected_session_id=(
            int(d["selected_session_id"]) if d.get("selected_session_id") else None
        ),
        stream_instance_id=(
            UUID(d["stream_instance_id"]) if d.get("stream_instance_id") else None
        ),
        stream_mode=d.get("stream_mode") or None,
        created_at=datetime.fromisoformat(d["created_at"]),
        expires_at=datetime.fromisoformat(d["expires_at"]),
        last_keepalive_at=datetime.fromisoformat(d["last_keepalive_at"]),
        revoked_reason=d.get("revoked_reason") or None,
        ws_connected=d.get("ws_connected") == "1",
        ws_disconnected_at=(
            datetime.fromisoformat(d["ws_disconnected_at"])
            if d.get("ws_disconnected_at")
            else None
        ),
        listeners=listeners if listeners is not None else [],
        selected_camera_id=d.get("selected_camera_id") or None,
        ttl_sec=int(d.get("ttl_sec", 60)),
        stream_state=d.get("stream_state") or None,
        stream_profile=d.get("stream_profile", "default"),
        stream_contract_version=int(d.get("stream_contract_version", 1)),
    )


def _decoded(raw, listeners=None) -> Lease:
    # RedisHelper uses decode_responses=True for every connection.
    from core.camera.media_clock import camera_media_clock

    lease = _dict_to_lease(cast(dict[str, str], raw), listeners)
    lease.camera_scoped = camera_media_clock.scoped(raw)
    return lease


def _mapping(lease: Lease) -> dict[FieldT, EncodableT]:
    return {key: value for key, value in _lease_to_dict(lease).items()}


LEASE_DUE = "l4d:cleanup:leases"


class RedisLeaseRegistry:
    def input_binding(self, lease: Lease) -> dict[str, str]:
        owner = self._active_ws_leases.get(lease.lease_id)
        if not owner:
            return {}
        return {
            "ws_owner": owner,
            "ws_connected": "1",
            "scope": "input",
            "media_channel": "exclusive",
            "stream_mode": "desktop",
            "org_id": str(lease.org_id),
            "device_id": str(lease.device_id),
            "sn": lease.sn,
            "lease_id": str(lease.lease_id),
            "revoked_reason": "",
            "owner_user_id": lease.owner_user_id,
            "owner_session_id": lease.owner_session_id or "",
            "selected_desktop_id": lease.selected_desktop_id or "",
            "stream_instance_id": str(lease.stream_instance_id or ""),
        }

    async def save_stream(self, lease: Lease, expected_stream: UUID | None) -> bool:
        key = f"l4d:lease:{lease.lease_id}"
        async with self._client.pipeline(transaction=True) as pipe:
            try:
                await pipe.watch(key)
                raw = await pipe.hgetall(key)
                if not raw:
                    return False
                current = _decoded(raw)
                if (
                    not current.is_active()
                    or current.stream_instance_id != expected_stream
                ):
                    return False
                fields = (
                    "stream_instance_id",
                    "stream_mode",
                    "stream_state",
                    "stream_profile",
                    "stream_contract_version",
                    "selected_desktop_id",
                    "selected_session_id",
                    "selected_camera_id",
                )
                data = _lease_to_dict(lease)
                pipe.multi()
                pipe.hset(key, mapping={k: data[k] for k in fields})
                if current.ws_disconnected_at and not lease.stream_instance_id:
                    pipe.zadd(LEASE_DUE, {str(lease.lease_id): time.time()}, lt=True)
                await pipe.execute()
                return True
            except WatchError:
                return False

    def __init__(self) -> None:
        self._leases_by_id: dict[UUID, Lease] = {}
        self._active_by_sn: dict[str, UUID] = {}
        self._active_ws_leases: dict[UUID, str] = {}
        self._listeners: dict[UUID, list[asyncio.Queue[str]]] = {}
        self._lock = asyncio.Lock()
        self._pubsub_task: asyncio.Task | None = None

    @property
    def _client(self):
        return redis_helper.get_client()

    def _revoked(self, raw: str) -> None:
        data = json.loads(raw)
        lid = UUID(data["lease_id"])
        _notify(self._listeners.get(lid, []), data.get("reason", "released"))

    async def _active(self):
        # Bound each batch and avoid KEYS plus per-device round trips.
        client = self._client
        cursor = 0
        while True:
            cursor, keys = await client.scan(
                cursor=cursor, match="l4d:lease:active:*", count=128
            )
            if keys:
                ids = [key for key in await client.mget(keys) if key]
                async with client.pipeline(transaction=False) as pipe:
                    for key in ids:
                        pipe.hgetall(f"l4d:lease:{key}")
                    for key, raw in zip(ids, await pipe.execute(), strict=True):
                        if raw and raw.get("lease_id") == key:
                            yield _decoded(raw), raw
            if not cursor:
                return

    async def acquire(
        self,
        org_id: int,
        device_id: int,
        sn: str,
        owner_user_id: str,
        owner_role: str,
        ttl_sec: int,
        scope: LeaseScope = "input",
        owner_session_id: str = "",
        media_channel: str = "exclusive",
    ) -> Lease:
        now = datetime.now(UTC)
        media_channel, key, siblings = reservation_slots(sn, scope, media_channel)
        active_key = f"l4d:lease:active:{key}"
        sibling_keys = [f"l4d:lease:active:{other}" for other in siblings]
        client = self._client

        for attempt in range(5):
            try:
                async with client.pipeline(transaction=True) as pipe:
                    await pipe.watch(active_key, *sibling_keys)
                    existing_id_str, *others = cast(
                        list[str | None], await pipe.mget(active_key, *sibling_keys)
                    )
                    for other_id in others:
                        if not other_id:
                            continue
                        other_key = f"l4d:lease:{other_id}"
                        await pipe.watch(other_key)
                        other = await pipe.hgetall(other_key)
                        if other:
                            check_sibling(
                                _decoded(other),
                                media_channel,
                                scope,
                                org_id,
                                device_id,
                                owner_user_id,
                                owner_session_id,
                            )
                    if existing_id_str is not None:
                        existing_hash_key = f"l4d:lease:{existing_id_str}"
                        # Revocation mutates the hash while deliberately retaining the
                        # active slot during FM drain. Watch both before reading.
                        await pipe.watch(existing_hash_key)
                        raw_data = await pipe.hgetall(existing_hash_key)
                        if raw_data:
                            existing = _decoded(
                                raw_data,
                                self._listeners.get(UUID(existing_id_str), []),
                            )
                            if lease_blocks_acquire(existing, now):
                                same_user = (
                                    existing.owner_user_id == owner_user_id
                                    and existing.org_id == org_id
                                    and existing.device_id == device_id
                                )
                                same_session = (
                                    existing.owner_session_id == owner_session_id
                                )
                                if same_user and same_session:
                                    check_channel(existing, scope, media_channel)
                                    if (
                                        not existing.is_active(now)
                                        or existing.scope == "files"
                                    ):
                                        raise LeaseConflictError(existing)
                                    existing.ttl_sec = ttl_sec
                                    existing.last_keepalive_at = now
                                    existing.expires_at = now + timedelta(
                                        seconds=ttl_sec
                                    )
                                    if existing.scope != scope:
                                        existing.scope = scope
                                    if existing.stream_mode is None and scope in (
                                        "stream",
                                        "input",
                                    ):
                                        existing.stream_mode = "desktop"

                                    pipe.multi()
                                    pipe.hset(
                                        existing_hash_key,
                                        mapping=_mapping(existing),
                                    )
                                    pipe.expire(existing_hash_key, ttl_sec + 30)
                                    pipe.zadd(
                                        LEASE_DUE,
                                        {
                                            str(
                                                existing.lease_id
                                            ): existing.expires_at.timestamp()
                                        },
                                        lt=True,
                                    )
                                    pipe.expire(
                                        active_key,
                                        ttl_sec
                                        + (
                                            FILES_DRAIN_GUARD_SECONDS
                                            if existing.scope == "files"
                                            else 0
                                        ),
                                    )
                                    await pipe.execute()

                                    return existing
                                else:
                                    raise LeaseConflictError(existing)

                    lease_id = uuid4()
                    lease_hash_key = f"l4d:lease:{lease_id}"
                    expires_at = now + timedelta(seconds=ttl_sec)
                    stream_mode = "desktop" if scope in ("stream", "input") else None
                    lease = Lease(
                        lease_id=lease_id,
                        org_id=org_id,
                        device_id=device_id,
                        sn=sn,
                        owner_user_id=owner_user_id,
                        owner_role=owner_role,
                        scope=scope,
                        owner_session_id=owner_session_id,
                        media_channel=media_channel,
                        stream_mode=stream_mode,
                        created_at=now,
                        expires_at=expires_at,
                        last_keepalive_at=now,
                        ttl_sec=ttl_sec,
                    )
                    pipe.multi()
                    pipe.set(
                        active_key,
                        str(lease_id),
                        ex=ttl_sec
                        + (FILES_DRAIN_GUARD_SECONDS if scope == "files" else 0),
                    )
                    pipe.hset(lease_hash_key, mapping=_mapping(lease))
                    pipe.expire(lease_hash_key, ttl_sec + 30)
                    pipe.zadd(
                        LEASE_DUE,
                        {str(lease_id): lease.expires_at.timestamp()},
                        lt=True,
                    )
                    await pipe.execute()

                    log.info(
                        "Lease acquired (redis): lease_id=%s sn=%s device_id=%s org_id=%s owner=%s scope=%s expires_at=%s",
                        lease.lease_id,
                        sn,
                        device_id,
                        org_id,
                        owner_user_id,
                        scope,
                        lease.expires_at.isoformat(),
                    )
                    return lease
            except WatchError:
                if attempt == 4:
                    raise
                continue
            except (RedisConnectionError, RedisTimeoutError) as exc:
                log.error(
                    "Redis connection error during lease acquire for sn=%s: %s",
                    sn,
                    exc,
                )
                raise

        raise RuntimeError("Failed to acquire lease due to concurrent retries")

    async def confirm_files_stopped(self, lease_id: UUID) -> bool:
        client = self._client
        key = f"l4d:lease:{lease_id}"
        for _ in range(5):
            try:
                async with client.pipeline(transaction=True) as pipe:
                    await pipe.watch(key)
                    data = await pipe.hgetall(key)
                    if (
                        not data
                        or data.get("scope") != "files"
                        or not data.get("revoked_reason")
                    ):
                        return False
                    active = f"l4d:lease:active:{data['sn']}"
                    await pipe.watch(active)
                    owner = await pipe.get(active)
                    pipe.multi()
                    pipe.hset(key, mapping={"stream_state": "fm_stopped"})
                    if owner == str(lease_id):
                        pipe.delete(active)
                    await pipe.execute()
                    return True
            except WatchError:
                continue
        return False

    async def touch(self, lease_id: UUID, ttl_sec: int) -> Lease | None:
        lease_hash_key = f"l4d:lease:{lease_id}"
        client = self._client
        for _ in range(5):
            try:
                async with client.pipeline(transaction=True) as pipe:
                    await pipe.watch(lease_hash_key)
                    raw_data = await pipe.hgetall(lease_hash_key)
                    if not raw_data:
                        return None
                    lease = _decoded(raw_data, self._listeners.get(lease_id, []))
                    now = datetime.now(UTC)
                    if not lease.is_active(now):
                        return None
                    active_key = f"l4d:lease:active:{lease.slot}"
                    await pipe.watch(active_key)
                    if await pipe.get(active_key) != str(lease_id):
                        return None
                    lease.last_keepalive_at = now
                    lease.expires_at = now + timedelta(seconds=ttl_sec)
                    lease.ttl_sec = ttl_sec
                    pipe.multi()
                    pipe.hset(
                        lease_hash_key,
                        mapping={
                            "last_keepalive_at": now.isoformat(),
                            "expires_at": lease.expires_at.isoformat(),
                            "ttl_sec": str(ttl_sec),
                        },
                    )
                    pipe.expire(lease_hash_key, ttl_sec + 30)
                    pipe.zadd(
                        LEASE_DUE,
                        {str(lease_id): lease.expires_at.timestamp()},
                        lt=True,
                    )
                    pipe.expire(
                        active_key,
                        ttl_sec
                        + (FILES_DRAIN_GUARD_SECONDS if lease.scope == "files" else 0),
                    )
                    await pipe.execute()
                return lease
            except WatchError:
                continue
        raise RuntimeError("Concurrent lease modification")

    async def upgrade_scope(
        self, lease_id: UUID, new_scope: LeaseScope
    ) -> Lease | None:
        key = f"l4d:lease:{lease_id}"
        for _ in range(5):
            try:
                async with self._client.pipeline() as pipe:
                    await pipe.watch(key)
                    raw = await pipe.hgetall(key)
                    if not raw:
                        return None
                    lease = _decoded(raw)
                    if not lease.is_active():
                        return None
                    require_compatible_scope(lease, new_scope)
                    lease.scope = new_scope
                    if lease.stream_mode is None and new_scope in ("stream", "input"):
                        lease.stream_mode = "desktop"
                    pipe.multi()
                    pipe.hset(
                        key,
                        mapping={
                            "scope": new_scope,
                            "stream_mode": lease.stream_mode or "",
                        },
                    )
                    await pipe.execute()
                    return lease
            except WatchError:
                continue
        raise RuntimeError("Concurrent lease modification")

    async def revoke(
        self,
        lease_id: UUID,
        reason: str = "released",
        owner_user_id: str | None = None,
        *,
        observed: dict | None = None,
    ) -> Lease | None:
        key = f"l4d:lease:{lease_id}"
        client = self._client
        for _ in range(5):
            try:
                async with client.pipeline() as pipe:
                    await pipe.watch(key)
                    raw = await pipe.hgetall(key)
                    if not raw or (observed is not None and observed != raw):
                        return None
                    lease = _decoded(raw)
                    if (
                        owner_user_id is not None
                        and lease.owner_user_id != owner_user_id
                    ):
                        raise PermissionError("Lease owner mismatch")
                    if lease.revoked_reason is not None:
                        return lease
                    active = f"l4d:lease:active:{lease.slot}"
                    await pipe.watch(active)
                    current = await pipe.get(active)
                    if observed is not None and current != str(lease_id):
                        return None
                    lease.revoked_reason = reason
                    ttl = 60
                    if lease.scope == "files":
                        ttl = max(
                            ttl,
                            int((lease.expires_at - datetime.now(UTC)).total_seconds())
                            + FILES_DRAIN_GUARD_SECONDS
                            + 30,
                        )
                    pipe.multi()
                    pipe.hset(key, "revoked_reason", reason)
                    pipe.zrem(LEASE_DUE, str(lease_id))
                    pipe.expire(key, ttl)
                    if current == str(lease_id) and lease.scope != "files":
                        pipe.delete(active)
                    pipe.publish(
                        "l4d:pubsub:lease_revoked",
                        json.dumps(
                            {
                                "lease_id": str(lease_id),
                                "sn": lease.sn,
                                "reason": reason,
                            }
                        ),
                    )
                    await pipe.execute()
                self._active_ws_leases.pop(lease_id, None)
                await _after_revoke(
                    lease, reason, list(self._listeners.get(lease_id, []))
                )
                return lease
            except WatchError:
                continue
        raise RuntimeError("Concurrent lease modification")

    async def revoke_by_owner(
        self,
        owner_user_id: str,
        owner_session_id: str | None = None,
        reason: str = "owner_logout",
    ) -> list[Lease]:
        revoked = []
        async for lease, _ in self._active():
            if (
                lease.is_active()
                and lease.owner_user_id == owner_user_id
                and (
                    owner_session_id is None
                    or lease.owner_session_id == owner_session_id
                )
            ):
                result = await self.revoke(lease.lease_id, reason, owner_user_id)
                if result:
                    revoked.append(result)
        return revoked

    async def get(self, lease_id: UUID) -> Lease | None:
        raw = await self._client.hgetall(f"l4d:lease:{lease_id}")
        return _decoded(raw) if raw else None

    async def get_active(self, sn: str, channel: str = "exclusive") -> Lease | None:
        now = datetime.now(UTC)
        active_key = f"l4d:lease:active:{slot(sn, channel)}"
        client = self._client
        try:
            active_id = await client.get(active_key)
            if not active_id:
                return None
            raw = await client.hgetall(f"l4d:lease:{active_id}")
            if not raw or raw.get("sn") != sn or raw.get("lease_id") != active_id:
                return None
            lease = _decoded(raw)
            from core.camera.media_clock import camera_media_clock

            if camera_media_clock.scoped(raw):
                try:
                    await camera_media_clock.export(lease)
                except ValueError:
                    return None
                return lease
            if not lease_blocks_acquire(lease, now):
                return None
            return lease
        except (RedisConnectionError, RedisTimeoutError) as exc:
            log.error(
                "Redis connection error during get_active for sn=%s: %s",
                sn,
                exc,
            )
            raise

    async def get_active_by_sn(self, sn: str) -> Lease | None:
        return await self.get_active(sn)

    async def _due(self):
        client = self._client
        ids = await client.zrangebyscore(
            LEASE_DUE, "-inf", time.time(), start=0, num=128
        )
        ids = cast(list[str], ids)
        if not ids:
            return
        # Claim before reading. Every concurrent shortening can enqueue an
        # earlier check, and a crash is repaired by the periodic full pass.
        async with client.pipeline() as pipe:
            pipe.zrem(LEASE_DUE, *ids)
            for lid in ids:
                pipe.hgetall(f"l4d:lease:{lid}")
            for lid, raw in zip(ids, (await pipe.execute())[1:], strict=True):
                if raw and raw.get("lease_id") == lid:
                    yield _decoded(raw), raw

    async def cleanup_expired(self, *, full: bool = True) -> list[tuple[Lease, str]]:
        now = datetime.now(UTC)
        grace = timedelta(seconds=settings.remote_input.ws_disconnect_grace_sec)
        from core.camera.media_clock import camera_media_clock

        expired = []
        async for lease, raw in self._active() if full else self._due():
            if lease.revoked_reason:
                continue
            deadline = lease.expires_at.timestamp()
            reason = None
            if camera_media_clock.scoped(raw):
                try:
                    snapshot = await camera_media_clock.export(lease)
                    deadline = time.time() + snapshot.media_remaining_ms / 1000
                except ValueError:
                    reason = "expired"
            elif lease.is_expired(now):
                reason = "expired"
            if (
                reason is None
                and lease.ws_disconnected_at is not None
                and not lease.ws_connected
                and not (
                    lease.scope in ("stream", "input")
                    and lease.stream_instance_id is not None
                )
            ):
                cutoff = lease.ws_disconnected_at + grace
                if now >= cutoff:
                    reason = "ws_disconnect_timeout"
                deadline = min(deadline, cutoff.timestamp())
            if reason:
                revoked = await self.revoke(lease.lease_id, reason, observed=raw)
                if revoked:
                    expired.append((revoked, reason))
                    continue
                # A concurrent write may have won the WATCH race. Recheck
                # while the original pointer exists, never a successor.
                if await self._client.get(f"l4d:lease:active:{lease.slot}") != str(
                    lease.lease_id
                ):
                    continue
                deadline = time.time()
            await self._client.zadd(LEASE_DUE, {str(lease.lease_id): deadline}, lt=True)
        return expired

    async def subscribe_revocation(self, lease_id: UUID) -> asyncio.Queue[str] | None:
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=1)
        async with self._lock:
            if self._pubsub_task is None or self._pubsub_task.done():
                self._pubsub_task = await relay(
                    self._client, "l4d:pubsub:lease_revoked", self._revoked
                )
            self._listeners.setdefault(lease_id, []).append(q)
        try:
            lease = await self.get(lease_id)
            if lease and not lease.revoked_reason:
                return q
        except BaseException:
            await self.unsubscribe_revocation(lease_id, q)
            raise
        await self.unsubscribe_revocation(lease_id, q)
        return None

    async def unsubscribe_revocation(
        self, lease_id: UUID, queue: asyncio.Queue[str]
    ) -> None:
        async with self._lock:
            listeners = self._listeners.get(lease_id)
            if listeners and queue in listeners:
                listeners.remove(queue)
                if not listeners:
                    self._listeners.pop(lease_id, None)

            if not self._listeners and self._pubsub_task:
                self._pubsub_task.cancel()
                await asyncio.gather(self._pubsub_task, return_exceptions=True)
                self._pubsub_task = None

    async def _ws(self, lease_id: UUID, connected: bool, owner: str) -> bool:
        key = f"l4d:lease:{lease_id}"
        for _ in range(5):
            try:
                async with self._client.pipeline() as pipe:
                    await pipe.watch(key)
                    raw = await pipe.hgetall(key)
                    if not raw:
                        return False
                    if connected:
                        current = _decoded(raw)
                        if raw.get("ws_connected") == "1" or not current.is_active():
                            return False
                        active = f"l4d:lease:active:{current.slot}"
                        await pipe.watch(active)
                        if await pipe.get(active) != str(lease_id):
                            return False
                    elif raw.get("ws_owner") != owner:
                        return False
                    disconnected_at = "" if connected else datetime.now(UTC).isoformat()
                    pipe.multi()
                    if not connected:
                        pipe.zadd(
                            LEASE_DUE,
                            {
                                str(lease_id): time.time()
                                + settings.remote_input.ws_disconnect_grace_sec
                            },
                            lt=True,
                        )
                    pipe.hset(
                        key,
                        mapping={
                            **(
                                {"scope": "stream"}
                                if not connected
                                and raw.get("scope") == "input"
                                and raw.get("stream_instance_id")
                                else {}
                            ),
                            "ws_connected": "1" if connected else "0",
                            "ws_owner": owner if connected else "",
                            "ws_disconnected_at": disconnected_at,
                        },
                    )
                    await pipe.execute()
                    return True
            except WatchError:
                continue
        raise RuntimeError("Concurrent WebSocket update")

    async def mark_ws_connected(self, lease_id: UUID) -> bool:
        async with self._lock:
            owner = uuid4().hex
            if lease_id in self._active_ws_leases or not await self._ws(
                lease_id, True, owner
            ):
                return False
            self._active_ws_leases[lease_id] = owner
            return True

    async def mark_ws_disconnected(self, lease_id: UUID) -> None:
        async with self._lock:
            if owner := self._active_ws_leases.pop(lease_id, None):
                await self._ws(lease_id, False, owner)


lease_registry: LeaseRegistryProtocol = RedisLeaseRegistry()
