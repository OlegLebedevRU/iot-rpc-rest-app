import asyncio
import importlib
import logging
import random
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager, contextmanager
from typing import cast

from aio_pika.exceptions import CONNECTION_EXCEPTIONS

# Импортируем маршруты и конфигурацию
from api import router as api_router
from apscheduler.jobstores.memory import MemoryJobStore
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

# Импортируем теги и константы из нового файла
from config.tags import TAGS_METADATA
from core import settings
from core.config import mask_amqp_url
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
from fastapi import FastAPI
from fastapi.openapi.docs import (
    get_redoc_html,
    get_swagger_ui_html,
    get_swagger_ui_oauth2_redirect_html,
)
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi_pagination import add_pagination
from sqlalchemy import text

log = setup_module_logger(__name__, "app_create_app.log")
logging.getLogger("logger_proxy").disabled = True

_RMQ_DEFINITIONS_SYNC_LOCK_KEY = 2026080501
_RMQ_DEFINITIONS_SYNC_ATTEMPTS = 5
_SUBSCRIBER_MODULES = (
    "core.topologys.fs_queues",
    "core.topologys.internal_bus",
)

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


def _registered_subscriber_count() -> int:
    return len(getattr(fs_router.broker, "_subscribers", []))


def _ensure_rabbit_subscribers_registered() -> None:
    """Import all modules that register FastStream subscribers.

    FastStream decorators run at import time.  Keeping these imports explicit in
    the application factory prevents a startup with declared queues but no
    consumers after refactors or broker restarts.
    """
    before = _registered_subscriber_count()
    for module_name in _SUBSCRIBER_MODULES:
        importlib.import_module(module_name)
    after = _registered_subscriber_count()
    log.info("RabbitMQ subscribers registered: %d (before=%d)", after, before)


async def _start_broker_with_retry() -> None:
    """Start the FastStream broker with exponential backoff + jitter.

    Retry policy is read from ``settings.faststream``.  Each attempt is wrapped
    in ``asyncio.wait_for`` so a single hung TCP connect does not block forever.

    aio-pika's robust connection (used internally by FastStream) will handle
    *runtime* reconnects after a successful startup.  This function only covers
    the "broker not yet reachable at boot" scenario.
    """
    cfg = settings.faststream
    masked_url = mask_amqp_url(str(cfg.url))
    max_retries = cfg.connect_max_retries  # -1 → infinite
    attempt = 0
    delay = cfg.connect_initial_delay

    while True:
        try:
            if cfg.connect_timeout > 0:
                await asyncio.wait_for(
                    fs_router.broker.start(), timeout=cfg.connect_timeout
                )
            else:
                await fs_router.broker.start()
            log.info(
                "Broker connected successfully on attempt %d: %s",
                attempt + 1,
                masked_url,
            )
            return
        except CONNECTION_EXCEPTIONS as exc:
            attempt += 1
            exhausted = (max_retries >= 0) and (attempt >= max_retries)
            if exhausted:
                log.error(
                    "Broker connection failed after %d attempt(s): %s — giving up. URL: %s",
                    attempt,
                    exc,
                    masked_url,
                )
                raise
            # Add jitter to avoid thundering-herd on mass restarts.
            jitter = random.uniform(0, cfg.connect_jitter * delay)
            actual_delay = delay + jitter
            log.warning(
                "Broker connection attempt %d failed (%s). Retrying in %.1fs… URL: %s",
                attempt,
                exc,
                actual_delay,
                masked_url,
            )
            await asyncio.sleep(actual_delay)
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
    """Periodic cleanup of expired remote input leases and pending commands."""
    from core.camera.control import camera_control
    from core.remote_input.leases import lease_registry
    from core.remote_input.pending import pending_registry
    from core.remote_input.publisher import send_ctl_command
    from core.remote_input.service import remote_input_service
    from core.remote_input.video_control import video_control

    while True:
        with _isolated("Remote input cleanup"):
            await asyncio.sleep(1.0)
            await lease_registry.cleanup_expired()
            await video_control.cleanup(remote_input_service, send_ctl_command)
            await camera_control.cleanup(remote_input_service, send_ctl_command)
            await pending_registry.expire()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    if settings.gunicorn.workers > 1:
        log.warning(
            "Memory-only state (remote_input, diagnostics) requires a single gunicorn worker (WEB_CONCURRENCY=1). "
            "Current workers=%d. Running with >1 workers will cause lease/pending/presence state desynchronization across workers! "
            "Consider WEB_CONCURRENCY=1 until Redis-backed state is implemented.",
            settings.gunicorn.workers,
        )

    with _isolated("Redis initialization"):
        await redis_helper.init_pool()

    await _start_broker_with_retry()
    if settings.remote_input.video_v2_enabled:
        from core.remote_input.video_control import video_control

        await video_control.store.reset_server_epoch()
    await declare_x_q()
    await _sync_rmq_device_definitions_on_startup()
    from core import portal_changes

    workers = [
        _initial_device_connections_sync_cold_boot,
        _remote_input_cleanup_loop,
        delivery_loop,
        portal_changes.run,
        inventory_delivery_loop,
    ]
    if settings.faststream.topology_watchdog_enabled:
        workers.append(_rmq_topology_watchdog)
    tasks = [asyncio.create_task(worker()) for worker in workers]
    scheduler = AsyncIOScheduler()
    scheduler.configure(jobstores={"default": MemoryJobStore()})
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
    with _isolated("Scheduler startup"):
        for name, callback, trigger, args in jobs:
            scheduler.add_job(
                callback,
                args=args,
                coalesce=True,
                trigger=trigger,
                id=name,
                replace_existing=True,
            )
        scheduler.start()

    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        for result in await asyncio.gather(*tasks, return_exceptions=True):
            if isinstance(result, Exception):
                log.warning("Background worker exited: %s", type(result).__name__)

        if scheduler.running:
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
    _ensure_rabbit_subscribers_registered()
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
    app.include_router(api_router)
    # The application lifespan already owns broker startup, retries and shutdown.
    fs_router.fastapi_config.set_application(app)

    # Billing API request counter middleware
    from core.middleware.billing_counter import BillingApiCounterMiddleware

    app.add_middleware(BillingApiCounterMiddleware)

    register_static_docs_routes(app)

    return app
