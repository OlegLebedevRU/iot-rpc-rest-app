import logging
from collections.abc import AsyncGenerator

from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from core.config import settings
from core.db_resilience import TimedPool, classify_driver_error, connect_with_retry

log = logging.getLogger(__name__)


class DatabaseHelper:
    def __init__(
        self,
        url: str,
        echo: bool = False,
        echo_pool: bool = False,
        pool_size: int = 5,
        max_overflow: int = 10,
        pool_timeout: float | None = None,
        connect_args: dict | None = None,
        retry_connect: bool = True,
    ) -> None:
        cfg = settings.db
        args = {
            "timeout": cfg.connect_timeout,
            "command_timeout": cfg.command_timeout,
            **(connect_args or {}),
        }
        if retry_connect:
            args["async_creator_fn"] = connect_with_retry
        self._options = {
            "hide_parameters": True,
            "url": url,
            "echo": echo,
            "echo_pool": echo_pool,
            "pool_pre_ping": True,
            "pool_timeout": cfg.pool_timeout if pool_timeout is None else pool_timeout,
            "pool_recycle": cfg.pool_recycle,
            "poolclass": TimedPool,
            "connect_args": args,
        }
        self._retry_connect = retry_connect
        self.engine = self._engine(pool_size, max_overflow)
        self.session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
            bind=self.engine,
            autoflush=False,
            autocommit=False,
            expire_on_commit=False,
        )

    def _engine(self, pool_size: int, max_overflow: int) -> AsyncEngine:
        engine = create_async_engine(
            pool_size=pool_size, max_overflow=max_overflow, **self._options
        )
        if self._retry_connect:
            event.listen(
                engine.sync_engine, "handle_error", classify_driver_error, retval=True
            )
        return engine

    def split_budget(self, slot: int, workers: int) -> None:
        """Rebind the preloaded factory before first use, including captured references."""
        cfg = settings.db
        if cfg.pool_size < workers + 1 or cfg.max_overflow < 0:
            raise ValueError("app1 requires a finite DB budget for all workers")

        def share(total: int) -> int:
            reserve = (total + 2) // 3
            if slot == 0:
                return reserve
            base, extra = divmod(total - reserve, workers)
            return base + int(slot <= extra)

        self.engine = self._engine(share(cfg.pool_size), share(cfg.max_overflow))
        self.session_factory.configure(bind=self.engine)

    async def dispose(self) -> None:
        await self.engine.dispose()
        log.info("Database engine disposed")

    async def session_getter(self) -> AsyncGenerator[AsyncSession]:
        async with self.session_factory() as session:
            yield session


db_helper = DatabaseHelper(
    url=str(settings.db.url),
    echo=settings.db.echo,
    echo_pool=settings.db.echo_pool,
    pool_size=settings.db.pool_size,
    max_overflow=settings.db.max_overflow,
)
