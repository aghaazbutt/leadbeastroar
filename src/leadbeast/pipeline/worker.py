"""Worker entrypoint: `python -m leadbeast.pipeline.worker`."""

from __future__ import annotations

import asyncio

from leadbeast.logging import configure_logging
from leadbeast.pipeline.app import app


async def main() -> None:
    configure_logging()
    async with app.open_async():
        try:
            await app.schema_manager.apply_schema_async()
        except Exception:  # noqa: BLE001 — idempotent; swallow if already applied
            pass
        await app.run_worker_async(queues=None, concurrency=4)


if __name__ == "__main__":
    asyncio.run(main())
