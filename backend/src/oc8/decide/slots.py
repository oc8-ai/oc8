"""The process's decision slots: how many `decide()` calls run at once.

Each `decide()` holds up to two database connections (the caller's and the
LLM path's own) for up to its total timeout, and the pool is 5 + 10: a burst
must not drain it. Auto's estimate has no LLM path and runs on the turn's own
session: while it runs it holds no connection beyond the turn's, and only
a short one afterwards to write its usage and audit.
Trigger preconditions (`oc8.events.sources`) and Auto's complexity estimate
(`oc8.modelrouter.auto_router`) share the slots, sized by
`OC8_DECISION_MAX_CONCURRENCY`. No imports beyond the settings, so both can
import it without a cycle."""

from __future__ import annotations

import asyncio

from oc8.config import get_settings

__all__ = ["decision_slots", "take_free_decision_slot"]

_slots: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None


def decision_slots() -> asyncio.Semaphore:
    """The slots, one semaphore per event loop (a semaphore is bound to the
    loop it first waits on)."""
    global _slots
    loop = asyncio.get_running_loop()
    if _slots is None or _slots[0] is not loop:
        _slots = (loop, asyncio.Semaphore(get_settings().decision_max_concurrency))
    return _slots[1]


async def take_free_decision_slot() -> bool:
    """Take a slot only if one is free now, never waiting. The caller
    releases it (`decision_slots().release()`) when its `decide()` ends."""
    slots = decision_slots()
    if slots.locked():
        return False
    # Not locked: acquire() takes the slot at once, without waiting.
    await slots.acquire()
    return True
