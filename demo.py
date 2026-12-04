#!/usr/bin/env python
"""
Demo entrypoint: cyclic synthetic round-2 showcase with mocked local API.

Shows the status page at http://127.0.0.1:8082
Uses only demo.db / demo.log / demo fixtures — never the working .env or wb_sync.db.
"""

import asyncio
from pathlib import Path

from wb_stock_sync.demo_support import run_demo_server

DEMO_ROOT = Path(__file__).resolve().parent


async def run_demo(root: Path = DEMO_ROOT, *, cycle_seconds: float | None = None) -> None:
    """Public demo entry used by tests and the CLI."""
    await run_demo_server(root, cycle_seconds=cycle_seconds)


if __name__ == "__main__":
    asyncio.run(run_demo())
