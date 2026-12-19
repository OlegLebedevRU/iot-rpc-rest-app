import asyncio
import logging
from typing import cast

import httpx
from aiormq import ChannelClosed, ConnectionClosed
from faststream.rabbit import ExchangeType, RabbitExchange, RabbitQueue
from faststream.rabbit.schemas.queue import ClassicQueueArgs
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from core import settings, worker_wake
from core.fs_broker import fs_router
from core.integrations.rmq_admin_api import RmqAdminApi

# Настройка логгера
from core.logging_config import setup_module_logger

log = setup_module_logger(__name__, "topology_declare.log")
logging.getLogger("aio_pika").setLevel(logging.WARNING)
logging.getLogger("aiormq").setLevel(logging.WARNING)
logging.getLogger("logger_proxy").setLevel(logging.WARNING)

# === Топология RMQ ===
topology = settings.rmq

# Обменники (amq.* существуют по умолчанию)
topic_exchange = RabbitExchange(
    name=topology.x_name, type=ExchangeType.TOPIC, declare=False
)
direct_exchange = RabbitExchange(
    name=topology.x_name_direct, type=ExchangeType.DIRECT, declare=False
)
event_exchange = RabbitExchange(
    name=topology.event_exchange_name, type=ExchangeType.TOPIC, declare=False
)

# Публикаторы
job_publisher = fs_router.publisher(exchange=direct_exchange)
topic_publisher = fs_router.publisher(exchange=topic_exchange)


# Очереди
def _standard(name: str, *, durable: bool = True) -> RabbitQueue:
    return RabbitQueue(
        name, durable=durable, arguments=cast(ClassicQueueArgs, topology.def_queue_args)
    )


q_ack = _standard(topology.ack_queue_name)
q_req = _standard(topology.req_queue_name)
q_evt = RabbitQueue(name=topology.evt_queue_name, durable=True)
q_result = RabbitQueue(name=topology.res_queue_name, durable=True)
q_out = _standard(topology.out_queue_name, durable=False)
q_ctl = RabbitQueue(
    name=topology.ctl_queue_name,
    durable=False,
    arguments=cast(ClassicQueueArgs, topology.ctl_queue_args),
)
q_fm = RabbitQueue(
    name=topology.fm_queue_name,
    durable=False,
    arguments={
        "x-message-ttl": 10000,
        "x-max-length": 1000,
        "x-max-length-bytes": 8 * 1024 * 1024,
        "x-overflow": "reject-publish",
    },
)
q_app = _standard(topology.app_queue_name)
q_svc = _standard(topology.svc_queue_name)
q_jobs = RabbitQueue(
    name=settings.ttl_job.queue_name,
    durable=False,
    arguments=cast(ClassicQueueArgs, topology.job_queue_args),
)
rmq_api_client_action = _standard(topology.api_clients_queue, durable=False)
webhook_action = RabbitQueue(
    name=settings.webhook.webhooks_queue,
    durable=False,
    arguments=cast(ClassicQueueArgs, settings.webhook.def_queue_args),
)
billing_action = RabbitQueue(
    name=settings.billing.billing_queue,
    durable=True,
    arguments=cast(ClassicQueueArgs, settings.billing.def_queue_args),
)
q_device_conn_events = RabbitQueue(
    name=topology.conn_events_queue_name,
    durable=True,
    arguments=cast(ClassicQueueArgs, topology.conn_event_queue_args),
)

# Список биндингов: (queue, routing_key, exchange)
BINDINGS: list[tuple[RabbitQueue, str, RabbitExchange]] = [
    (q_fm, f"dev.*.{topology.suffix_fm_result}", topic_exchange),
    (q_req, topology.routing_key_dev_request, topic_exchange),
    (q_ack, topology.routing_key_dev_ack, topic_exchange),
    (q_evt, topology.routing_key_dev_event, topic_exchange),
    (q_result, topology.routing_key_dev_result, topic_exchange),
    (q_out, topology.routing_key_dev_output, topic_exchange),
    (q_ctl, topology.routing_key_dev_control, topic_exchange),
    (q_app, topology.routing_key_dev_app, topic_exchange),
    (q_svc, topology.routing_key_dev_svc, topic_exchange),
    (q_device_conn_events, topology.routing_key_conn_created, event_exchange),
    (q_device_conn_events, topology.routing_key_conn_closed, event_exchange),
    (q_jobs, settings.ttl_job.queue_name, direct_exchange),
    (rmq_api_client_action, topology.api_clients_queue, direct_exchange),
    (webhook_action, settings.webhook.webhooks_queue, direct_exchange),
    (billing_action, settings.billing.billing_queue, direct_exchange),
]


@retry(
    stop=stop_after_attempt(5),
    wait=wait_exponential(multiplier=1, max=10),
    retry=retry_if_exception_type((ConnectionClosed, ChannelClosed)),
    reraise=True,
    before_sleep=lambda state: log.warning(
        "AMQP topology attempt %d failed", state.attempt_number
    ),
)
async def declare_x_q() -> None:
    broker = fs_router.broker
    exchanges = {}
    queues = {}
    for queue, key, exchange in BINDINGS:
        async with asyncio.timeout(10):
            if exchange.name not in exchanges:
                exchanges[exchange.name] = await broker.declare_exchange(exchange)
            if queue.name not in queues:
                queues[queue.name] = await broker.declare_queue(queue)
            await queues[queue.name].bind(
                exchange=exchanges[exchange.name], routing_key=key
            )
    await broker.declare_queue(worker_wake.wake_queue(worker_wake.RPC))


def missing_consumers(channels: list[dict], consumers: list[dict]) -> set[str]:
    active = {item["queue"]["name"] for item in consumers}
    required = {q.name for q, _, _ in BINDINGS} | {
        worker_wake.RPC,
        worker_wake.INVENTORY,
        worker_wake.CAMERA,
    }
    users = {c["user"] for c in channels if c["vhost"] == "/"}
    missing = (required - active) | ({"portal_watch_v1", "portal_files_v1"} - users)
    if not any(name.startswith("portal.watch.") for name in active):
        missing.add("portal.watch.*")
    return missing


async def check_consumers() -> None:
    async with httpx.AsyncClient(
        base_url=RmqAdminApi._admin_url(), timeout=5
    ) as client:
        channels, consumers = await asyncio.gather(
            client.get("api/channels?columns=user,vhost"),
            client.get("api/consumers/%2F?columns=queue"),
        )
    missing = missing_consumers(
        channels.raise_for_status().json(), consumers.raise_for_status().json()
    )
    if missing:
        log.error("RabbitMQ missing channels or consumers: %s", sorted(missing))
