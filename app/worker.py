"""Worker entrypoint: process background jobs only (no task runner).

Run: python -m app.worker
"""

import asyncio
import logging

from app.core.config import settings

logging.basicConfig(
    level=getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)


async def main():
    from app.core.database import init_db
    from app.jobs.dispatcher import worker_forever

    await init_db()
    await worker_forever()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
