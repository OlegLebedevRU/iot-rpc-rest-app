"""Loss-tolerant portal invalidations. Actual state is read under normal authorization."""

import asyncio
import hmac
import json
import logging
import time
from collections import OrderedDict
from uuid import UUID

from faststream.rabbit import ExchangeType, QueueType, RabbitExchange, RabbitQueue
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from core.config import settings
from core.fs_broker import fs_router
from core.models.db_helper import db_helper
from core.models.devices import Device, DeviceOrgBind
from core.models.remote_sessions import RemoteSessionEvent

log = logging.getLogger(__name__)
exchange = RabbitExchange("portal.changes.v1", type=ExchangeType.FANOUT, durable=True)
_pending: dict[str, set[str]] = {}
_ready = asyncio.Event()


# Quality reports can arrive every second. Publish the owner's public projection
# once per five seconds, independently of the number of browser subscribers.
_last_quality: OrderedDict[str, tuple[str, float]] = OrderedDict()
_quality: dict[str, tuple[str, bool]] = {}


def quality_changed(sn: str, stream: str, camera: bool) -> None:
    try:
        stream = str(UUID(stream))
    except ValueError, TypeError, AttributeError:
        return
    now = time.monotonic()
    previous = _last_quality.get(sn)
    if previous and previous[0] == stream and now - previous[1] < 5:
        return
    changed(sn, "quality")
    if sn not in _pending:
        return
    _quality[sn] = (stream, camera)
    _last_quality[sn] = (stream, now)
    _last_quality.move_to_end(sn)
    if len(_last_quality) > 1024:
        _last_quality.popitem(last=False)


async def public_quality(sn: str, stream: str, camera: bool) -> dict:
    if camera:
        from core.camera.quality import camera_quality

        value = await camera_quality.get(sn, stream)
    else:
        from core.remote_input.runtime_quality import runtime_quality

        value = await runtime_quality.get(sn, stream)
    # Nested native reports and pending command records are internal to IoT.
    return {
        key: item
        for key, item in value.items()
        if isinstance(item, (str, int, float, bool, type(None)))
        and key
        in {
            "available",
            "quality_revision",
            "generation",
            "requested_generation",
            "status",
            "requested_kbps",
            "applied_kbps",
            "ceiling_kbps",
            "bitrate_min_kbps",
            "source_origin",
            "persistence",
            "report_age_ms",
            "transport_available",
            "transport_age_ms",
            "transport_pressure",
            "delivery_kbps",
            "raw_replaced",
            "raster_available",
            "raster_step",
            "coded_width",
            "coded_height",
            "initial_width",
            "initial_height",
            "last_idr_bytes",
        }
    }


def changed(sn: str, kind: str) -> None:
    if sn and len(sn) <= 128 and (sn in _pending or len(_pending) < 1024):
        _pending.setdefault(sn, set()).add(kind)
        _ready.set()


async def run() -> None:
    while True:
        await _ready.wait()
        await asyncio.sleep(0.15)
        batch = _pending.copy()
        quality = _quality.copy()
        _quality.clear()
        _pending.clear()
        _ready.clear()
        try:
            async with asyncio.timeout(3):
                async with db_helper.session_factory() as db:
                    rows = (
                        await db.execute(
                            select(Device.sn, Device.device_id, DeviceOrgBind.org_id)
                            .join(
                                DeviceOrgBind,
                                DeviceOrgBind.device_id == Device.device_id,
                            )
                            .where(
                                Device.sn.in_(batch.keys()),
                                Device.is_deleted.is_(False),
                                DeviceOrgBind.org_id > 0,
                            )
                        )
                    ).all()
                for sn, device, org in rows:
                    event = {
                        "v": 1,
                        "org": org,
                        "device": device,
                        "kinds": sorted(batch[sn]),
                    }
                    if sn in quality and settings.auth.internal_service_key:
                        stream, camera = quality[sn]
                        projection = {
                            "stream": stream,
                            "at": time.time_ns() // 1000000,
                            "value": await public_quality(sn, stream, camera),
                        }
                        event["quality"] = projection
                        signed = json.dumps(
                            ["portal-quality-v1", org, device, projection],
                            sort_keys=True,
                            separators=(",", ":"),
                        ).encode()
                        event["signature"] = hmac.digest(
                            settings.auth.internal_service_key.encode(),
                            signed,
                            "sha256",
                        ).hex()
                    await fs_router.broker.publish(
                        event,
                        exchange=exchange,
                        persist=False,
                        mandatory=False,
                    )
        except Exception:
            log.warning(
                "Portal change batch unavailable; readers reconcile", exc_info=True
            )


SESSION_STREAM = RabbitQueue(
    "app1.session.events.v1",
    QueueType.STREAM,
    durable=True,
    arguments={
        "x-max-age": "3D",
        "x-max-length-bytes": 128 * 1024**2,
        "x-stream-max-segment-size-bytes": 8 * 1024**2,
    },
)
_stream: asyncio.Queue[bytes] = asyncio.Queue(1024)


def mark_feed(session: Session, row: RemoteSessionEvent) -> None:
    transaction = session.get_nested_transaction() or session.get_transaction()
    body = json.dumps(
        {
            "v": 1,
            "event_id": row.event_id,
            "cursor": row.cursor,
            "event_type": row.event_type,
            "occurred_at": row.occurred_at.isoformat(),
        }
    ).encode()
    session.info.setdefault((_stream, transaction), []).append((row.sn, body))


@event.listens_for(Session, "after_transaction_end")
def _discard(session, transaction):
    session.info.pop((_stream, transaction), None)


@event.listens_for(Session, "after_commit")
def _committed(session):
    transaction = session.get_nested_transaction() or session.get_transaction()
    batch = session.info.pop((_stream, transaction), ())
    if not batch:
        return
    if transaction.nested:
        session.info.setdefault((_stream, transaction.parent), []).extend(batch)
        return
    for sn, body in batch:
        changed(sn, "feed")
        try:
            _stream.put_nowait(body)
        except asyncio.QueueFull:
            log.warning("Session stream buffer full; reconcile from database")


async def publish_stream() -> None:
    """Shadow projection only. The session journal remains authoritative."""
    while True:
        body = await _stream.get()
        while True:
            try:
                async with asyncio.timeout(5):
                    await fs_router.broker.publish(
                        body,
                        routing_key=SESSION_STREAM.name,
                        persist=True,
                        mandatory=True,
                    )
                break
            except Exception:
                log.exception("Session stream unavailable, retrying")
                await asyncio.sleep(5)
        _stream.task_done()
