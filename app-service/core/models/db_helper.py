import logging
from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from core.config import settings

log = logging.getLogger(__name__)


class DatabaseHelper:
    def __init__(
        self,
        url: str,
        echo: bool = False,
        echo_pool: bool = False,
        pool_size: int = 5,
        max_overflow: int = 10,
        pool_timeout: float = 30,
        connect_args: dict | None = None,
    ) -> None:
        self.engine: AsyncEngine = create_async_engine(
            hide_parameters=True,
            url=url,
            echo=echo,
            echo_pool=echo_pool,
            pool_size=pool_size,
            max_overflow=max_overflow,
            pool_pre_ping=True,
            pool_timeout=pool_timeout,
            connect_args=connect_args or {},
        )
        self.session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
            bind=self.engine,
            autoflush=False,
            autocommit=False,
            expire_on_commit=False,
        )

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

        self.engine = create_async_engine(
            str(cfg.url),
            hide_parameters=True,
            echo=cfg.echo,
            echo_pool=cfg.echo_pool,
            pool_size=share(cfg.pool_size),
            max_overflow=share(cfg.max_overflow),
            pool_pre_ping=True,
        )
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
