"""Running requests side by side."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Iterable
from typing import Any


async def together(work: Iterable[Awaitable[Any]]) -> list[Any]:
    """Run all of it at the same time; the results keep the order given.

    When one fails, or the caller is cancelled, the others are cancelled and
    awaited before the error goes on, so nothing of this call still talks to
    Odoo after it has ended. The error raised is the first one that occurred.
    """
    tasks = [asyncio.ensure_future(item) for item in work]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
