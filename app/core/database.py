from functools import wraps
from typing import AsyncGenerator, Callable, TypeVar

from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker

from .config import settings

# Тип для аннотаций
T = TypeVar("T")

# Создание async engine
#
# `DB_POOL=null` disables connection reuse. A pooled asyncpg connection
# belongs to the event loop that opened it, so a reused one would break in a
# process that runs parts of its work in another loop (the test suite runs
# several unittest-style cases in a loop of their own).
from sqlalchemy.pool import NullPool

async_engine = create_async_engine(
    settings.POSTGRES_URL.replace("postgresql://", "postgresql+asyncpg://"),
    echo=settings.DEBUG,
    pool_pre_ping=True,
    pool_recycle=3600,  # Пересоздавать соединения каждые 60 минут
    poolclass=NullPool if settings.DB_POOL.strip().lower() == "null" else None,
)

# Создание синхронного engine
#
# `POSTGRES_URL` names the asyncpg driver for the async engine above. A sync
# engine cannot use it, so the URL is re-pointed at psycopg (the sync driver the
# wheel smoke test asserts): setup scripts and migration tests use this one as
# `app.core.database.engine`.


def sync_database_url(url: str) -> str:
    """Return `url` with the synchronous psycopg driver.

    Every sync consumer must use this: `Settings.POSTGRES_URL` names asyncpg,
    and handing that URL to `create_engine` fails on first use with
    `MissingGreenlet`. Alembic (`migrations/env.py`) has the same constraint.
    """
    return url.replace("postgresql+asyncpg://", "postgresql+psycopg://").replace(
        "postgresql://", "postgresql+psycopg://"
    )


engine = create_engine(
    sync_database_url(settings.POSTGRES_URL),
    echo=settings.DEBUG,
    pool_pre_ping=True,
    pool_recycle=3600,
)

# Создаем асинхронную фабрику сессий
async_session_maker = async_sessionmaker(async_engine, expire_on_commit=False, class_=AsyncSession)

# Создаем синхронную фабрику сессий
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# Async session factory
AsyncSessionLocal = async_sessionmaker(
    autocommit=False, autoflush=False, bind=async_engine, class_=AsyncSession, expire_on_commit=False
)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """
    Асинхронный генератор сессий для FastAPI Dependency Injection.
    Использование:
            async def some_endpoint(db: AsyncSession = Depends(get_db)):
                    # ... работа с БД ...
    """
    # `async with` closes the session itself — an extra explicit close() here
    # triggers IllegalStateChangeError when this generator is finalised
    # (e.g. by the loop's async-generator shutdown).
    async with async_session_maker() as session:
        yield session


def new_session() -> AsyncSession:
    """
    Создать самостоятельную сессию (вне FastAPI DI).

    Вызывающий обязан закрыть её сам (``await session.close()``), лучше всего
    в ``finally``. Для сервисов/CLI, которые не получают сессию извне.
    """
    return async_session_maker()


def with_db_session(func: Callable[..., T]) -> Callable[..., T]:
    """
    Асинхронный декоратор для автоматического управления сессией БД.
    Пример использования:
            @with_db_session
            async def some_function():
                    # ... работа с БД ...
    """

    @wraps(func)
    async def wrapper(self, *args, **kwargs):
        # Если session уже передан, используем его
        if "session" in kwargs and kwargs["session"] is not None:
            return await func(self, *args, **kwargs)

        async with async_session_maker() as session:
            try:
                result = await func(self, *args, session=session, **kwargs)
                await session.commit()
                return result
            except Exception as e:
                await session.rollback()
                raise e

    return wrapper


async def _check_startup_schema(conn) -> None:
    """Only a verified contraction can leave historical FK targets absent."""
    from sqlalchemy import inspect

    from app.models import Base
    from app.tasks.maintenance import check_guards

    intact = await check_guards(conn, allow_parked=False)
    present = await conn.run_sync(lambda sync: inspect(sync).get_table_names(schema=settings.DB_SCHEMA))
    if "social_sources" not in present or "sources" in present:
        raise RuntimeError("Expected social_sources only. Check the social source migration.")
    if intact:
        return
    required = {
        table.name
        for table in Base.metadata.tables.values()
        if table.schema == settings.DB_SCHEMA and not table.info.get("initial_install_only")
    }
    if required.difference(present):
        raise RuntimeError("Incomplete schema after schedule retirement")


async def init_db() -> None:
    """Validate the migrated database before starting web maintenance. Never issue DDL."""
    from sqlalchemy import text

    from app.tasks.schedule_storage import require_retired_storage

    async with async_engine.begin() as conn:
        await conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        await _check_startup_schema(conn)
        await require_retired_storage(conn)
