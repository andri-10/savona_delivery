"""Worker process entry point: `python -m app.workers`.

Phase 0 placeholder. The outbox dispatcher (P2), telemetry pollers (P3) and the planning
orchestrator (P4) are registered here as they are built.
"""

import asyncio
import logging
import signal

from app.core.config import get_settings
from app.core.db import dispose_engine
from app.core.logging import configure_logging

logger = logging.getLogger("app.workers")


async def run() -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    logger.info("Worker started (no workers registered yet)")
    await stop.wait()
    await dispose_engine()
    logger.info("Worker stopped")


def main() -> None:
    configure_logging(get_settings())
    asyncio.run(run())


if __name__ == "__main__":
    main()
