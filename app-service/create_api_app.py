import asyncio
import importlib
import logging
import os
import random
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager, contextmanager
from itertools import count
from typing import cast

from aio_pika.exceptions import CONNECTION_EXCEPTIONS

# Импортируем маршруты и конфигурацию
from api import router as api_router
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

# Импортируем теги и константы из нового файла
from config.tags import TAGS_METADATA
from core import settings
from core.config import mask_amqp_url
from core.db_resilience import DatabaseUnavailable
from core.fs_broker import fs_router
from core.logging_config import setup_module_logger
from core.models import db_helper
from core.redis_helper import redis_helper
from core.services.billing import BillingService
from core.services.device_task_processing import act_ttl
from core.services.devices import DeviceService
from core.services.rpc_result_webhooks import delivery_loop
from core.services.terminal_inventory_delivery import (
    delivery_loop as inventory_delivery_loop,
)
from core.topologys.declare import check_consumers, declare_x_q
from fastapi import FastAPI, Request, WebSocket
from fastapi.openapi.docs import (
    get_redoc_html,
    get_swagger_ui_html,
    get_swagger_ui_oauth2_redirect_html,
)
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi_pagination import add_pagination
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

log = setup_module_logger(__name__, "app_create_app.log")
logging.getLogger("logger_proxy").disabled = True

_RMQ_DEFINITIONS_SYNC_LOCK_KEY = 2026080501
_RMQ_DEFINITIONS_SYNC_ATTEMPTS = 5
SUMMARY = """
## 📚 Основные элементы АПИ

### 🧩 Поддерживаемые разделы
| Тег | Краткое описание |
|-----|------------------|
| **Device tasks** | Команды устройствам (создание и отслеживание задач) |
| **Device events** | Получение и фильтрация событий с пагинацией и инкрементальной выборкой |
| **Devices** | Реестр устройств организации и управление тегами |
| **Gauges** | Показания датчиков и метрик оборудования |
| **Webhooks** | Настройка вебхуков для получения событий |

### 🔐 Безопасность
- Все эндпоинты требуют заголовок `x-api-key`
- Принадлежность ресурсов к организации проверяется автоматически

"""


@contextmanager
def _isolated(job: str):
    """Keep independent maintenance jobs running without leaking endpoint URLs."""
    try:
        yield
    except Exception as exc:  # noqa: BLE001 - individual jobs fail independently
        log.warning("%s failed: %s", job, type(exc).__name__)


async def _start_broker_with_retry() -> None:
    """Retry initial startup. Runtime recovery belongs to aio-pika."""
    cfg = settings.faststream
    endpoint = mask_amqp_url(str(cfg.url))
    delay = cfg.connect_initial_delay
    timeout = cfg.connect_timeout if cfg.connect_timeout > 0 else None
    for attempt in count(1):
        try:
            async with asyncio.timeout(timeout):
                await fs_router.broker.start()
            log.info("Broker connected on attempt %d: %s", attempt, endpoint)
            return
        except CONNECTION_EXCEPTIONS as exc:
            if 0 <= cfg.connect_max_retries <= attempt:
                log.error("Broker unavailable after %d attempts: %s", attempt, endpoint)
                raise
            pause = delay + random.uniform(0, cfg.connect_jitter * delay)
            log.warning(
                "Broker attempt %d failed (%s), retrying in %.1fs",
                attempt,
                type(exc).__name__,
                pause,
            )
            await asyncio.sleep(pause)
            delay = min(delay * cfg.connect_backoff_factor, cfg.connect_max_delay)


async def _rmq_topology_watchdog() -> None:
    """Restore bindings and detect disconnected services without logging client data."""
    interval = settings.faststream.topology_watchdog_interval
    while True:
        await asyncio.sleep(interval)
        with _isolated("RabbitMQ topology watchdog"):
            await declare_x_q()
            await check_consumers()


async def _sync_rmq_device_definitions_on_startup() -> None:
    """Reconcile RabbitMQ MQTT users and ACL from the devices stored in DB.

    RabbitMQ definitions are persisted in `/var/lib/rabbitmq`, but they can be lost
    after accidental volume removal or startup from a clean broker.  The DB remains
    the source of truth for registered devices, so app startup re-applies users,
    permissions and topic-permissions idempotently.  A PostgreSQL advisory lock
    prevents a thundering herd when gunicorn starts multiple workers.
    """
    from core.services.rmq_admin import RmqAdmin

    for attempt in range(1, _RMQ_DEFINITIONS_SYNC_ATTEMPTS + 1):
        try:
            async with db_helper.session_factory() as session, session.begin():
                lock_acquired = await session.scalar(
                    text("SELECT pg_try_advisory_xact_lock(:lock_key)"),
                    {"lock_key": _RMQ_DEFINITIONS_SYNC_LOCK_KEY},
                )
                if not lock_acquired:
                    log.info(
                        "RabbitMQ device ACL sync skipped: another worker holds the lock"
                    )
                    return

                result = await RmqAdmin.set_device_definitions(session)

            log.info("RabbitMQ device ACL sync completed: %s", result)
            return
        except Exception as exc:  # noqa: BLE001 - bounded startup retry
            if attempt >= _RMQ_DEFINITIONS_SYNC_ATTEMPTS:
                log.error(
                    "RabbitMQ device ACL sync failed after %d attempts; startup continues: %s",
                    attempt,
                    exc,
                )
                return

            delay = min(2**attempt, 10)
            log.warning(
                "RabbitMQ device ACL sync attempt %d/%d failed (%s). Retrying in %ds…",
                attempt,
                _RMQ_DEFINITIONS_SYNC_ATTEMPTS,
                exc,
                delay,
            )
            await asyncio.sleep(delay)


async def _initial_device_connections_sync_cold_boot() -> None:
    await asyncio.sleep(1)
    await _periodic_device_reconciliation_job()


async def _periodic_device_reconciliation_job() -> None:
    with _isolated("Device reconciliation"):
        async with db_helper.session_factory() as session:
            await DeviceService.reconcile_device_connections(
                session,
                time_budget=settings.rmq.device_sync_time_budget_sec,
                chunk_size=settings.rmq.device_sync_chunk_size,
            )


async def _remote_input_cleanup_loop() -> None:
    """Periodic cleanup of expired leases and video state."""
    from core.remote_input.leases import RedisLeaseRegistry, lease_registry
    from core.remote_input.publisher import send_ctl_command
    from core.remote_input.service import remote_input_service
    from core.remote_input.video_control import video_control

    repair_at = 0.0
    loop = asyncio.get_running_loop()
    while True:
        full = loop.time() >= repair_at
        with _isolated("Remote input cleanup"):
            if isinstance(lease_registry, RedisLeaseRegistry):
                await lease_registry.cleanup_expired(full=full)
            else:
                await lease_registry.cleanup_expired()
            await video_control.cleanup(
                remote_input_service, send_ctl_command, full=full
            )
            if full:
                repair_at = loop.time() + 30
        await asyncio.sleep(1.0)


def _schedule() -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler()
    tick = settings.ttl_job.tick_interval
    jobs = (
        (settings.ttl_job.id_name, act_ttl, IntervalTrigger(minutes=tick), [tick]),
        (
            "device_reconciliation_job",
            _periodic_device_reconciliation_job,
            IntervalTrigger(seconds=settings.rmq.device_poll_interval_sec),
            [],
        ),
        (
            "billing_monthly_calc",
            _billing_monthly_job,
            CronTrigger(day=1, hour=0, minute=15),
            [],
        ),
    )
    for name, callback, trigger, args in jobs:
        scheduler.add_job(callback, args=args, coalesce=True, trigger=trigger, id=name)
    scheduler.start()
    return scheduler


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    from core import portal_changes
    from core.remote_input.pending import pending_registry
    from core.remote_input.video_control import video_control

    # Direct ASGI startup (including tests) keeps a single combined lifecycle.
    role = getattr(app.state, "role", "combined")
    fd = getattr(app.state, "bootstrap_fd", None)
    background = role != "http"
    tasks: list[asyncio.Future] = []
    scheduler = None
    try:
        if background:
            importlib.import_module("core.topologys.fs_queues")
            importlib.import_module("core.topologys.internal_bus")
            importlib.import_module("core.topologys.ctl")
        log.info(
            "role=%s subscribers=%d",
            role,
            len(getattr(fs_router.broker, "_subscribers", [])),
        )
        with _isolated("Redis initialization"):
            await redis_helper.init_pool()

        if role == "http" and fd is not None:
            async with asyncio.timeout(settings.gunicorn.timeout - 2):
                while not os.pread(fd, 1, 2):
                    await asyncio.sleep(0.05)
        pending_registry.forward = video_control.store.forward = role == "coordinator"
        if role == "http":
            tasks.append(await pending_registry.listen())
            tasks.append(await video_control.store.listen())
        await _start_broker_with_retry()
        # Each process drains only its own post-commit hints.
        workers: list[Callable[[], Awaitable[None]]] = [
            portal_changes.run,
            portal_changes.publish_stream,
        ]
        if background:
            await declare_x_q()
            if fd is None or not os.pread(fd, 1, 2):
                if settings.remote_input.video_v2_enabled:
                    await video_control.store.reset_server_epoch()
                await _sync_rmq_device_definitions_on_startup()
                workers.append(_initial_device_connections_sync_cold_boot)
                if fd is not None:
                    os.pwrite(fd, b"1", 2)
            workers.extend((delivery_loop, inventory_delivery_loop))
            if settings.faststream.topology_watchdog_enabled:
                workers.append(_rmq_topology_watchdog)
            scheduler = _schedule()
            workers.append(_remote_input_cleanup_loop)
            if settings.camera.monotonic_runtime_enabled:
                from core.camera.reconciliation import checks

                workers.append(checks.listen)
        if settings.camera.monotonic_runtime_enabled:
            from core.camera.changes import listen

            workers.append(listen)

        tasks.extend(asyncio.ensure_future(worker()) for worker in workers)
        yield
    finally:
        for task in tasks:
            task.cancel()
        for result in await asyncio.gather(*tasks, return_exceptions=True):
            if isinstance(result, Exception):
                log.warning("Background worker exited: %s", type(result).__name__)
        if scheduler and scheduler.running:
            with _isolated("Scheduler shutdown"):
                scheduler.shutdown()
        broker = fs_router.broker
        stop = getattr(broker, "stop", None) or getattr(broker, "close", None)
        for close in (stop, redis_helper.close_pool, db_helper.dispose):
            if callable(close):
                with _isolated("Resource shutdown"):
                    await cast(Callable[[], Awaitable[object]], close)()


async def _billing_monthly_job() -> None:
    """APScheduler job: calculate billing for the previous month on the 1st."""
    with _isolated("Monthly billing"):
        async with db_helper.session_factory() as session:
            count = await BillingService.calculate_previous_month(session)
            log.info("Billing monthly job completed: %d orgs processed", count)


def get_scalar_api_reference_html(
    openapi_url: str,
    title: str = "Leo4 IoT Platform - API Reference",
) -> str:
    return f"""<!doctype html>
<html>
  <head>
    <title>{title}</title>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <link rel="icon" type="image/x-icon" href="/favicon.ico">
    <style>
      body {{
        margin: 0;
        padding: 0;
      }}
    </style>
  </head>
  <body>
    <div id="app"></div>
    <script
      id="api-reference"
      data-url="{openapi_url}"
      src="https://cdn.jsdelivr.net/npm/@scalar/api-reference"
    ></script>
    <script>
      Scalar.createApiReference('#app', {{
        url: '{openapi_url}',
      }})
    </script>
  </body>
</html>"""


def register_static_docs_routes(app: FastAPI) -> None:
    @app.get("/docs", include_in_schema=False)
    async def scalar_docs_html() -> HTMLResponse:
        openapi_url = str(app.openapi_url or "/openapi.json")
        return HTMLResponse(
            get_scalar_api_reference_html(
                openapi_url=openapi_url,
                title=f"{app.title} - API Reference",
            )
        )

    @app.get("/swagger", include_in_schema=False)
    @app.get("/legacy-docs", include_in_schema=False)
    async def custom_swagger_ui_html() -> HTMLResponse:
        return get_swagger_ui_html(
            openapi_url=str(app.openapi_url),
            title=app.title + " - Swagger UI",
            oauth2_redirect_url=app.swagger_ui_oauth2_redirect_url,
            swagger_js_url="https://unpkg.com/swagger-ui-dist@5/swagger-ui-bundle.js",
            swagger_css_url="https://unpkg.com/swagger-ui-dist@5/swagger-ui.css",
            swagger_favicon_url="/favicon.ico",
        )

    @app.get(str(app.swagger_ui_oauth2_redirect_url), include_in_schema=False)
    async def swagger_ui_redirect() -> HTMLResponse:
        return get_swagger_ui_oauth2_redirect_html()

    @app.get("/redoc", include_in_schema=False)
    async def redoc_html() -> HTMLResponse:
        return get_redoc_html(
            openapi_url=str(app.openapi_url),
            title=app.title + " - ReDoc",
            redoc_js_url="https://unpkg.com/redoc@next/bundles/redoc.standalone.js",
        )


def create_app(create_custom_static_urls: bool = True) -> FastAPI:
    app = FastAPI(
        title="Leo4",
        version="0.2.1",
        description=f"{SUMMARY}",
        default_response_class=JSONResponse,
        lifespan=lifespan,
        openapi_tags=TAGS_METADATA,
        docs_url=None,
        redoc_url=None,
    )
    add_pagination(app)

    @app.get("/ready", include_in_schema=False)
    async def ready() -> JSONResponse:
        try:
            async with asyncio.timeout(3), db_helper.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        except DatabaseUnavailable, SQLAlchemyError, OSError:
            return JSONResponse(
                {"status": "unavailable"}, 503, headers={"Cache-Control": "no-store"}
            )
        return JSONResponse({"status": "ok"}, headers={"Cache-Control": "no-store"})

    @app.exception_handler(DatabaseUnavailable)
    async def unavailable(request: Request | WebSocket, exc: DatabaseUnavailable):
        if isinstance(request, WebSocket):
            await request.close(code=1013)
            return
        headers = {"Cache-Control": "no-store"}
        # A POST creating a device command has no idempotency key.
        if request.method in {"GET", "HEAD"}:
            headers["Retry-After"] = "5"
        return JSONResponse({"detail": "database_unavailable"}, 503, headers=headers)

    app.include_router(api_router)
    # The application lifespan already owns broker startup, retries and shutdown.
    fs_router.fastapi_config.set_application(app)

    # Billing API request counter middleware
    from core.middleware.billing_counter import BillingApiCounterMiddleware

    app.add_middleware(BillingApiCounterMiddleware)

    register_static_docs_routes(app)

    return app
