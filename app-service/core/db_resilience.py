"""Bound physical connects and report transient PostgreSQL failures."""

import asyncio
import logging
import random
import ssl
from time import monotonic

import asyncpg
from sqlalchemy.engine import ExceptionContext
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.pool import AsyncAdaptedQueuePool, PoolProxiedConnection

log = logging.getLogger(__name__)


class DatabaseUnavailable(Exception):
    """The commit outcome can be unknown. Never replay a transaction here."""


class DatabaseTraceFilter(logging.Filter):
    """Keep broker error counts but emit at most one DB traceback per minute."""

    _next_trace = 0.0

    def filter(self, record: logging.LogRecord) -> bool:
        if record.exc_info and isinstance(record.exc_info[1], DatabaseUnavailable):
            now = monotonic()
            if now < self._next_trace:
                record.exc_info = None
                record.exc_text = None
            else:
                self._next_trace = now + 60
        return True


def temporary_failure(exc: BaseException) -> bool:
    if isinstance(exc, DBAPIError) and exc.connection_invalidated:
        return True
    original = exc.orig if isinstance(exc, DBAPIError) else exc
    state = getattr(original, "sqlstate", None) or ""
    return (
        state.startswith("08")
        or state in {"53300", "57P01", "57P02", "57P03", "57014", "55P03"}
        or isinstance(
            original,
            (
                DatabaseUnavailable,
                PoolTimeout,
                TimeoutError,
                ConnectionError,
                asyncpg.PostgresConnectionError,
            ),
        )
    )


async def connect_with_retry(*args, **kwargs) -> asyncpg.Connection:
    # SQLAlchemy's asyncpg adapter supplies the parsed URL and TLS options.
    for attempt in range(3):
        try:
            return await asyncpg.connect(*args, **kwargs)
        except ssl.SSLError:
            raise
        except (OSError, asyncpg.PostgresError) as exc:
            if not isinstance(exc, OSError) and not temporary_failure(exc):
                raise
            if attempt == 2:
                raise DatabaseUnavailable from exc
            await asyncio.sleep(random.uniform(0, 0.1 * 2**attempt))
    raise AssertionError("unreachable")


def classify_driver_error(context: ExceptionContext) -> Exception | None:
    # Restrict timeout classification to the driver, never HTTP/MQTT calls
    # which may share the same request-scoped session.
    if not isinstance(context.original_exception, Exception):
        return None  # Preserve cancellation and shutdown.
    if context.is_pre_ping and context.is_disconnect:
        return None  # Let SQLAlchemy replace a stale connection on checkout.
    exc = context.sqlalchemy_exception or context.original_exception
    if not isinstance(exc, DatabaseUnavailable) and (
        context.is_disconnect or temporary_failure(exc)
    ):
        return DatabaseUnavailable()
    return None


class TimedPool(AsyncAdaptedQueuePool):
    _next_warning = 0.0
    _suppressed = 0

    def connect(self) -> PoolProxiedConnection:
        start = monotonic()
        failure = None
        try:
            return super().connect()
        except Exception as exc:
            failure = type(exc.__cause__ or exc).__name__
            if not isinstance(exc, DatabaseUnavailable) and temporary_failure(exc):
                raise DatabaseUnavailable from exc
            raise
        finally:
            now = monotonic()
            elapsed = (now - start) * 1000
            if failure or elapsed >= 250:
                if now >= self._next_warning:
                    log.warning(
                        "db_checkout elapsed_ms=%.1f error=%s suppressed=%d %s",
                        elapsed,
                        failure,
                        self._suppressed,
                        self.status(),
                    )
                    self._next_warning = now + 30
                    self._suppressed = 0
                else:
                    self._suppressed += 1
