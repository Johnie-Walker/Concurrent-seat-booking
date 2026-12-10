"""PostgreSQL connection pool (asyncpg).

We write raw SQL on purpose: the concurrency guarantees live in the exact SQL
statements, so hiding them behind an ORM would make them harder to see.
"""

import asyncio
import logging

import asyncpg

from .config import settings

log = logging.getLogger(__name__)

_pool: asyncpg.Pool | None = None


async def init_pool(retries: int = 20) -> None:
    global _pool
    for attempt in range(1, retries + 1):
        try:
            _pool = await asyncpg.create_pool(
                settings.database_url,
                min_size=settings.db_pool_min,
                max_size=settings.db_pool_max,
                command_timeout=30,
            )
            return
        except (OSError, asyncpg.PostgresError) as exc:
            log.warning("Postgres not ready (attempt %d/%d): %s", attempt, retries, exc)
            await asyncio.sleep(1)
    raise RuntimeError("Could not connect to Postgres")


async def close_pool() -> None:
    if _pool is not None:
        await _pool.close()


def pool() -> asyncpg.Pool:
    if _pool is None:
        raise RuntimeError("Database pool not initialised")
    return _pool
