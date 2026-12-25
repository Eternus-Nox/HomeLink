"""Starts HomeLink."""
from __future__ import annotations

import asyncio
import logging
import os
import signal
from pathlib import Path

from aiohttp import web

from . import VERSION
from .core import Core, RedactingHandler
from .server import Dashboard


async def run() -> None:
    os.umask(0o077)
    core = Core(Path(os.environ.get("HL_DATA", "/data")), poll=float(os.environ.get("HL_POLL", "1")))
    root = logging.getLogger("homelink")
    root.setLevel(logging.INFO)
    root.propagate = False
    root.addHandler(RedactingHandler(core))
    root.info("HomeLink %s is starting", VERSION)
    stop = asyncio.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(number, stop.set)
    # The dashboard comes first, so it is there even when a module has trouble starting.
    runner = web.AppRunner(Dashboard(core).app(), access_log=None, handle_signals=False, shutdown_timeout=2)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.environ.get("HL_PORT", "8099"))).start()
    await core.start()
    root.info("HomeLink is ready")
    try:
        await stop.wait()
    finally:
        root.info("HomeLink is stopping")
        await core.stop()
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(run())
