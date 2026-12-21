"""Durable camera clients and a separately owned per-SN issuer executor."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import logging
import os
import time
from datetime import timedelta
from uuid import UUID, uuid4

from core import worker_wake
from core.camera import changes
from core.camera.contract import bounded_json
from core.camera.runtime_inbox import enqueue, remember
from core.camera.runtime_state import (
    SUCCESS,
    CameraMachine,
    archive,
    increase,
    pending_renewal,
    record_ack,
    renewal,
)
from core.camera.runtime_store import AuthorityStore
from core.camera.runtime_wire import CameraRuntimeCommand, digest
from core.config import settings

log = logging.getLogger(__name__)


async def retain_live(value: dict) -> None:
    """Extend metadata only. Never rewrite START or wake status subscribers."""
    from typing import cast

    from fastapi import HTTPException
    from redis.exceptions import WatchError

    from core.camera.control import camera_control, epoch_of
    from core.remote_input.service import remote_input_service
    from core.remote_input.video_control import video_control

    store = video_control.store
    key = store.key(value["sn"])
    for _ in range(10):
        async with store.client.pipeline(transaction=True) as pipe:
            try:
                await pipe.watch(key, "l4d:video:server-epoch")
                record = store.decode(cast(str | None, await pipe.get(key))).get(
                    "camera_stream"
                )
                if (
                    not record
                    or record.get("state") not in ("starting", "running")
                    or not record.get("admission_revision")
                    or record.get("media_clock_id") != value.get("media_clock_id")
                    or hashlib.sha256(epoch_of(record).start_json.encode()).hexdigest()
                    != value["start_hash"]
                ):
                    raise ValueError("camera_stream_not_live")
                lease = await camera_control.publisher_lease(
                    remote_input_service, value, pipe
                )
                if (
                    not lease
                    or str(lease.stream_instance_id) != value["stream_instance_id"]
                ):
                    raise ValueError("camera_stream_not_live")
                pipe.multi()
                pipe.expire(key, 300, gt=True)
                await pipe.execute()
                return
            except HTTPException as exc:
                raise ValueError("camera_stream_not_live") from exc
            except WatchError:
                continue
    raise ValueError("camera_retention_busy")


class CameraRuntime:
    def __init__(
        self,
        store=None,
        send=None,
        authority=None,
        monotonic=None,
        wall=None,
        *,
        owns_issuer: bool = True,
    ):
        self.store = store or AuthorityStore()
        self.send = send or self.publish
        self.authority = authority or self.check_lease
        self.monotonic = monotonic or (lambda: time.monotonic_ns() // 1000000)
        self.wall = wall or (lambda: time.time_ns() // 1000000)
        self._pid = None
        self._owner = ""
        self.clocks = {}
        self.last_ticks = {}
        self.due = {}
        self.confirmed: dict[str, str] = {}
        self.owns_issuer = owns_issuer
        self.worker_progress = time.monotonic()

    @property
    def owner(self) -> str:
        if not self.owns_issuer:
            raise ValueError("camera_client_cannot_own_issuer")
        # Gunicorn preload must not clone a process identity/clock into children.
        if self._pid != os.getpid():
            self._pid = os.getpid()
            self._owner = str(uuid4())
            self.clocks = {}
            self.last_ticks.clear()
            self.due.clear()
            self.confirmed.clear()
        return self._owner

    async def _poll(
        self, sn: str, key: str, *, ack: bool = False, renewing: bool = False
    ) -> dict | None:
        if isinstance(self.store, AuthorityStore):
            return await self.store.poll(sn, key, ack=ack, renewing=renewing)
        return await self.store.get(sn)

    async def submit(
        self, sn: str, action: str, value: dict, timeout: float = 10
    ) -> dict | bool:
        if not settings.camera.monotonic_runtime_enabled:
            raise ValueError("camera_monotonic_runtime_disabled")
        bounded_json(value, 32768, 12)
        if value.get("sn", sn) != sn:
            raise ValueError("camera_runtime_sn_mismatch")
        remote = not self.owns_issuer and isinstance(self.store, AuthorityStore)
        direct = remote and action == "ack" and value.get("result") in SUCCESS
        event = None
        lock = (
            self.store.locked(
                sn, ack_id=value["command_id"] if direct else None, inbox=True
            )
            if remote
            else self.store.locked(sn)
        )
        async with lock as (row, now):
            state = row.state
            # STOP retires active before sending. Cleanup can race the terminal
            # event, but must never jump an earlier job (in particular START).
            if action == "stop" and not state["jobs"] and state["active"] is None:
                raise ValueError("camera_stream_not_live")
            if (
                action == "ack"
                and value["command_id"] not in state["command_order"]
                and not renewal(state, value["command_id"])
            ):
                return False
            # The matching ACK may retire a released renewal, never a held
            # command or a queued barrier. Only the issuer handles rejection.
            if (
                direct
                and row.owner
                and row.owner_until
                and row.owner_until > now
                and state["enrolled"]
                and not state["jobs"]
                and (
                    not state["outbox"] or pending_renewal(state) == value["command_id"]
                )
            ):
                if not record_ack(state, value):
                    return False
                job_id = None
            else:
                job_id = enqueue(
                    state,
                    action,
                    copy.deepcopy(value),
                    now,
                    now + timedelta(seconds=timeout),
                )
                # Subscribe before commit: a concurrent issuer may already be awake.
                event = changes.subscribe(sn) if remote else None
        if job_id is None:
            await changes.notify(sn)
            return True
        if not self.owns_issuer:
            await worker_wake.notify(worker_wake.CAMERA, sn)
        began = self.monotonic()
        deadline = began + int(timeout * 1000)
        while self.monotonic() < deadline:
            if self.monotonic() < began:
                raise ValueError("camera_issuer_clock_regressed")
            if self.owns_issuer:
                await self.pump(sn)
            if event is not None:
                await changes.wait(event, deadline - self.monotonic())
                if self.monotonic() >= deadline:
                    break
                event = changes.subscribe(sn)
            state = await self._poll(sn, job_id, renewing=action == "renew_live")
            if state and (live := renewal(state, job_id)):
                return live["message"]
            result = state["results"].get(job_id) if state is not None else None
            if result is not None:
                if "error" in result:
                    raise ValueError(result["error"])
                return result["value"]
            if event is None:
                await asyncio.sleep(0.025)
        raise TimeoutError("camera_runtime_job_timeout")

    async def pump(self, sn: str) -> None:
        if not self.owns_issuer:
            raise ValueError("camera_client_cannot_own_issuer")
        # All workers may enqueue. Exactly one owner interprets local monotonic
        # fields. Takeover invalidates these fields before reading any requests.
        owner = self.owner
        async with self.store.locked(sn) as (row, db_now):
            state = row.state
            if row.owner != owner or sn not in self.clocks:
                if row.owner_until is not None and row.owner_until > db_now:
                    return
                state["generation"] = increase(state["generation"])
                state.update(
                    epoch=str(uuid4()),
                    enrolled=False,
                    pending=None,
                    ready=None,
                    active=None,
                    outbox=[],
                    commands={},
                    command_order=[],
                    completed=None,
                    completed_hello=None,
                )
                row.owner = owner
                self.clocks[sn] = (self.monotonic(), self.wall(), state["epoch"])
                self.last_ticks[sn] = state["last_tick"] = self.clocks[sn][0]
            origin = self.clocks.get(sn)
            if not origin or origin[2] != state["epoch"]:
                raise ValueError("camera_issuer_clock_lost")
            tick = self.monotonic()
            if tick < origin[0] or tick < self.last_ticks.get(
                sn, state.get("last_tick", origin[0])
            ):
                # Do not publish or rebase on a regressed clock.
                state.update(
                    enrolled=False, pending=None, ready=None, active=None, outbox=[]
                )
                row.owner_until = db_now
                self.clocks.pop(sn, None)
                return
            self.last_ticks[sn] = tick
            # A lost device ACK is not grounds to resend a broker-confirmed
            # command. Its receipt remains available for a late ACK or NACK.
            delivered = self.confirmed.pop(sn, None)
            if delivered and delivered == pending_renewal(state):
                state["outbox"] = []
            if row.owner_until is None or row.owner_until <= db_now + timedelta(
                seconds=5
            ):
                row.owner_until = db_now + timedelta(seconds=10)
            CameraMachine(state, tick, origin[1] + tick - origin[0]).expire()
            from datetime import datetime

            batch_size = min(len(state["jobs"]), 16)
            for _ in range(batch_size):
                job = state["jobs"].pop(0)
                try:
                    if datetime.fromisoformat(job["until"]) <= db_now:
                        raise ValueError("camera_job_expired")
                    # The job has been popped. No other consumer owns this value.
                    value = job["value"]
                    if job["action"] == "quality":
                        from core.camera.quality_policy import quality_enabled

                        if not quality_enabled(sn):
                            raise ValueError("camera_quality_disabled")
                    live_renew = job["action"] == "renew_live"
                    action = "renew" if live_renew else job["action"]
                    if action in ("start", "renew", "quality"):
                        budget = await self.authority(sn, value)
                        # Two conservative TTL samples can differ by the Redis
                        # round trip. Shorten the command deadline before commit,
                        # never extend it or relax the final publication fence.
                        if live_renew and value.get("contract_version") == 3:
                            budget -= 25
                        value["budget_ms"] = budget
                    if live_renew and value.get("contract_version") == 3:
                        # The FIFO job ID also identifies its command. Publish only
                        # after commit. A failed guard discards this small draft.
                        active = state["active"]
                        if not active:
                            raise ValueError("camera_stream_not_live")
                        draft = {
                            **state,
                            "active": active.copy(),
                            "outbox": state["outbox"].copy(),
                        }
                        CameraMachine(draft, tick, origin[1] + tick - origin[0]).apply(
                            "renew", value, renewal_id=job["id"]
                        )
                        await retain_live(value)
                        previous = active.get("renewal")
                        if previous and not previous.get("ack"):
                            # Preserve late ACK/NACK and ambiguous delivery retries.
                            archive(draft, previous)
                        state = row.state = draft
                        continue
                    updated = copy.deepcopy(state)
                    machine = CameraMachine(updated, tick, origin[1] + tick - origin[0])
                    result = machine.apply(action, value)
                    if live_renew:
                        # Publish only after the Redis fence and durable commit.
                        # Failure discards the candidate sequence, deadline and outbox.
                        if not isinstance(result, dict):
                            raise ValueError("camera_command_invalid")
                        await retain_live(value)
                        if not machine.apply(
                            "release", {"command_id": result["command_id"]}
                        ):
                            raise ValueError("camera_renewal_missing")
                    state = row.state = updated
                    state["results"][job["id"]] = {"value": result}
                except ValueError as exc:
                    state["results"][job["id"]] = {"error": str(exc)}
                remember(state, "result", job["id"])
            # Previous transaction has durably committed every outbound payload.
            deadlines = [
                state[k]["deadline"] for k in ("active", "ready", "pending") if state[k]
            ]
            # Held messages cannot be published before the Redis reservation.
            # Discard expired entries in this transaction instead of relocking.
            state["outbox"] = [
                entry for entry in state["outbox"] if entry["deadline"] > tick
            ]
            deadlines.extend(entry["deadline"] for entry in state["outbox"])
            if state["jobs"]:
                deadlines.append(tick)
            refresh = tick + max(
                0, int((row.owner_until - db_now).total_seconds() * 1000) - 2000
            )
            # Enrollment alone is not work. The next durable job can reacquire
            # this idle fence, or a successor can invalidate the epoch under lock.
            if deadlines:
                self.due[sn] = min(refresh, *deadlines)
            else:
                self.due.pop(sn, None)
            needs_flush = any(not entry["held"] for entry in state["outbox"])
        if batch_size and isinstance(self.store, AuthorityStore):
            await changes.notify(sn)
        if needs_flush:
            await self.flush(sn)

    async def flush(self, sn: str) -> None:
        if not self.owns_issuer:
            raise ValueError("camera_client_cannot_own_issuer")
        async with self.store.locked(sn) as (row, db_now):
            if (
                row.owner != self.owner
                or row.owner_until is None
                or row.owner_until <= db_now
            ):
                return
            origin = self.clocks.get(sn)
            if not origin or origin[2] != row.state["epoch"]:
                return
            tick = self.monotonic()
            if tick < self.last_ticks.get(sn, row.state["last_tick"]):
                return
            pending = []
            live_id = pending_renewal(row.state)
            if live_id and live_id == self.confirmed.get(sn):
                return
            for entry in row.state["outbox"]:
                tick = self.monotonic()
                remaining = entry["deadline"] - tick
                if remaining <= 0:
                    continue
                if entry["held"]:
                    pending.append(entry)
                    continue
                message = entry["message"]
                if message["type"] == "stream_quality_set":
                    from core.camera.quality_policy import quality_enabled

                    if not quality_enabled(sn):
                        continue
                if message["issuer_epoch"] != row.state["epoch"]:
                    continue
                if message["type"] in (
                    "stream_start",
                    "lease_renew",
                    "stream_quality_set",
                ):
                    try:
                        receipt = renewal(
                            row.state, message["command_id"]
                        ) or row.state["commands"].get(message["command_id"], {})
                        authority_value = {
                            **message,
                            **{
                                k: receipt[k]
                                for k in (
                                    "media_clock_id",
                                    "media_lease_expires_at",
                                    "owner_user_id",
                                    "owner_session_id",
                                )
                                if k in receipt
                            },
                        }
                        lease_budget = await self.authority(sn, authority_value)
                        remaining = entry["deadline"] - self.monotonic()
                        if remaining <= 0 or lease_budget < remaining:
                            log.warning(
                                "camera publish skipped op=%s id=%s remaining_ms=%s authority_ms=%s",
                                message["type"],
                                message["command_id"],
                                remaining,
                                lease_budget,
                            )
                            continue
                    except ValueError:
                        log.warning(
                            "camera publish denied op=%s id=%s",
                            message["type"],
                            message["command_id"],
                        )
                        continue
                try:
                    # Hold the durable fence lock through broker confirmation.
                    # No successor owner can claim/advance generation meanwhile.
                    await asyncio.wait_for(self.send(sn, message, remaining), 2)
                    if live_id:
                        # Keep the committed outbox intact until the terminal
                        # ACK (or next issuer turn). No separate UPDATE here.
                        self.confirmed[sn] = live_id
                        return
                except Exception:  # noqa: BLE001
                    # Ambiguous delivery retries identical bytes/ID, still fenced.
                    pending.append(entry)
            if any(not entry["held"] for entry in pending):
                self.due[sn] = min(self.due.get(sn, tick + 250), tick + 250)
            row.state["outbox"] = pending
            if (
                not pending
                and not row.state["jobs"]
                and not any(row.state[k] for k in ("active", "ready", "pending"))
            ):
                self.due.pop(sn, None)

    async def command(
        self, action: str, epoch, lease=None, readiness_nonce: str | None = None
    ) -> CameraRuntimeCommand:
        identity = epoch.identity
        value = {k: identity[k] for k in ("sn", "lease_id", "stream_instance_id")}
        if epoch.start["contract_version"] == 3:
            if not epoch.media_clock_id:
                raise ValueError("camera_media_clock_required")
            value["media_clock_id"] = epoch.media_clock_id
            if action == "start":
                value["media_lease_expires_at"] = epoch.start["lease_expires_at"]
        if action == "renew_live":
            value.update(
                contract_version=epoch.start["contract_version"],
                start_hash=hashlib.sha256(epoch.start_json.encode()).hexdigest(),
            )
        if action == "start":
            value.update(
                command_id=epoch.start["operation_id"],
                descriptor_sha256=digest(epoch.start["descriptor"]),
                readiness_nonce=readiness_nonce,
            )
        if lease is not None:
            value.update(
                owner_user_id=lease.owner_user_id,
                owner_session_id=lease.owner_session_id,
            )
        result = await self.submit(identity["sn"], action, value)
        if not isinstance(result, dict):
            raise ValueError("camera_command_invalid")  # noqa: TRY004
        return CameraRuntimeCommand(result)

    async def release(self, command: CameraRuntimeCommand) -> None:
        await self.submit(
            command.root["sn"], "release", {"command_id": str(command.command_id)}
        )

    async def accept_ack(self, sn: str, value: dict) -> bool:
        try:
            safe = {
                k: value[k]
                for k in (
                    "command_id",
                    "sn",
                    "lease_id",
                    "stream_instance_id",
                    "result",
                )
                if k in value
            }
            return bool(await self.submit(sn, "ack", safe))
        except ValueError:
            return False

    async def wait_ack(self, command: CameraRuntimeCommand, timeout: float = 15):
        from core.remote_input.pending import PendingResult

        began = self.monotonic()
        deadline = began + int(timeout * 1000)
        while self.monotonic() < deadline:
            if self.monotonic() < began:
                raise ValueError("camera_issuer_clock_regressed")
            sn = command.root["sn"]
            event = changes.subscribe(sn)
            key = str(command.command_id)
            state = await self._poll(sn, key, ack=True)
            ack = None
            if state is not None:
                receipt = renewal(state, key) or state["commands"].get(key)
                if receipt is None:
                    raise ValueError("camera_command_retired")
                ack = receipt.get("ack")
            if ack:
                return PendingResult(
                    result=ack.get("result", "nack"),
                    stream_instance_id=UUID(ack["stream_instance_id"]),
                    expires_at_ms=command.expires_at_ms,
                )
            if isinstance(self.store, AuthorityStore):
                await changes.wait(event, deadline - self.monotonic())
            else:
                await asyncio.sleep(0.025)
        raise TimeoutError("camera_ack_timeout")

    @staticmethod
    async def check_lease(sn: str, value: dict) -> int:
        from core.redis_helper import redis_helper
        from core.remote_input.leases import lease_registry

        lease = await lease_registry.get(UUID(value["lease_id"]))
        from core.camera.media_clock import camera_media_clock

        camera3 = getattr(lease, "camera_scoped", None) if lease else False
        if camera3 is None:
            camera3 = camera_media_clock.scoped(
                await camera_media_clock.client.hgetall(
                    f"l4d:lease:{value['lease_id']}"
                )
            )
        media_lease = None
        if camera3:
            media_lease, lease = await camera_media_clock.read(lease)
            if value.get("media_clock_id") != media_lease.media_clock_id:
                raise ValueError("camera_media_clock_mismatch")
        if (
            not lease
            or (camera3 and str(lease.lease_id) != value["lease_id"])
            or (not camera3 and not lease.is_active())
            or lease.sn != sn
            or lease.scope != "stream"
        ):
            raise ValueError("camera_lease_invalid")
        if (
            lease.stream_instance_id is not None
            and str(lease.stream_instance_id) != value["stream_instance_id"]
        ):
            raise ValueError("camera_lease_invalid")
        for key in ("owner_user_id", "owner_session_id"):
            if key in value and value[key] != getattr(lease, key):
                raise ValueError("camera_lease_owner_changed")
        # The v3 clock already read the active pointer and PTTL under
        # WATCH. Only older leases need a separate active-key transaction.
        if media_lease is not None:
            if media_lease.sampled_mono_ms is None:
                raise ValueError("camera_media_clock_lost_or_expired")
            elapsed = camera_media_clock.monotonic() - media_lease.sampled_mono_ms
            if elapsed < 0:
                raise ValueError("camera_media_clock_lost_or_expired")
            remaining = media_lease.media_remaining_ms - elapsed
            if "media_lease_expires_at" in value:
                expiry = value["media_lease_expires_at"]
                if type(expiry) is not int:
                    raise ValueError("camera_media_lease_invalid")
                if media_lease.coordinate_now_ms is None:
                    raise ValueError("camera_media_clock_lost_or_expired")
                remaining = min(
                    remaining, expiry * 1000 - media_lease.coordinate_now_ms - elapsed
                )
            if remaining <= 0:
                raise ValueError("camera_lease_invalid")
            return remaining

        client = redis_helper.get_client()
        key = f"l4d:lease:active:{sn}"
        before = time.monotonic_ns() // 1000000
        async with client.pipeline(transaction=True) as pipe:
            pipe.get(key)
            pipe.pttl(key)
            active, remaining = await pipe.execute()
        remaining -= time.monotonic_ns() // 1000000 - before
        if active != value["lease_id"] or remaining <= 0:
            raise ValueError("camera_lease_invalid")
        return min(60000, remaining)

    @staticmethod
    async def publish(sn: str, message: dict, ttl_ms: int) -> None:
        if type(ttl_ms) is not int or not 0 < ttl_ms <= 60000:
            raise ValueError("camera_transport_ttl_invalid")
        from core.topologys.declare import topic_publisher

        correlation = message.get(
            "command_id", message.get("enrollment_id", message.get("readiness_nonce"))
        )
        await topic_publisher.publish(
            routing_key=f"{settings.rmq.prefix_srv}.{sn}.{settings.rmq.suffix_control}",
            message=message,
            correlation_id=UUID(correlation),  # pyright: ignore[reportArgumentType]
            # RabbitMQ maps AMQP persistent delivery to MQTT QoS1. aio-pika's
            # numeric expiration is seconds; retain the original remaining ms.
            persist=True,
            expiration=timedelta(milliseconds=ttl_ms),
            headers={"correlationData": correlation, "ctl_type": message["type"]},
        )


# HTTP/MQTT ingress workers only enqueue and await durable results. They must
# never allocate an issuer clock or assume ownership when Gunicorn recycles.
camera_runtime = CameraRuntime(owns_issuer=False)


async def camera_runtime_loop(runtime: CameraRuntime, wait=None) -> None:
    if not runtime.owns_issuer:
        raise ValueError("camera_client_cannot_own_issuer")
    delay = 0.1
    reconcile_at = 0.0
    hints = set()
    while True:
        failed = False
        try:
            if settings.camera.monotonic_runtime_enabled:
                if time.monotonic() >= reconcile_at:
                    async with asyncio.timeout(10):
                        candidates = await runtime.store.candidates()
                        if wait is not None and isinstance(
                            runtime.store, AuthorityStore
                        ):
                            await changes.heartbeat(runtime.owner)
                    reconcile_at = time.monotonic() + 4
                else:
                    candidates = []
                if wait is not None:
                    # Do not lose a wake or a local expiry coinciding with repair.
                    tick = runtime.monotonic()
                    due = {
                        sn for sn, deadline in runtime.due.items() if deadline <= tick
                    }
                    candidates = list(dict.fromkeys([*candidates, *hints, *due]))
                hints.clear()
                runtime.worker_progress = time.monotonic()
                for sn in candidates:
                    try:
                        async with asyncio.timeout(40):
                            if wait is not None:
                                runtime.due.pop(sn, None)
                            await runtime.pump(sn)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        failed = True
                        runtime.clocks.pop(sn, None)
                        log.exception("Camera runtime authority failed: sn=%s", sn)
                    runtime.worker_progress = time.monotonic()
        except asyncio.CancelledError:
            raise
        except Exception:
            failed = True
            runtime.clocks.clear()
            log.exception("Camera runtime pump failed")
        runtime.worker_progress = time.monotonic()
        delay = min(5, max(1, delay * 2)) if failed else 0.1
        if wait is None:
            await asyncio.sleep(delay)
        else:
            timeout = max(0, reconcile_at - time.monotonic())
            if runtime.due:
                timeout = min(
                    timeout,
                    max(0, (min(runtime.due.values()) - runtime.monotonic()) / 1000),
                )
            hints = await wait(delay if failed else timeout)
