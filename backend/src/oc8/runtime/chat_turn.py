"""What a chat turn's wake-up continues from the turn itself (spec §11).

A delegation ends the Copilot's leg; its wake-up is a new run that answers
the same person. Two facts of the turn must reach it, and only it: whether
the person switched on Web for that message, and how many pages the turn
already fetched (the per-turn fetch cap). They ride on the sub-run under one
key -- never as `web_search` itself: the person's switch is the Copilot's,
and the sub-run's agent follows its own "Web search" switch
(`oc8.websearch.service.wanted`), whether the turn had Web on or not -- and
the wake-up restores them.

Dependency-free, like `oc8.runtime.ended`, so the executor and the control
tools can both import it.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

CHAT_TURN_KEY = "chat_turn"

#: The run-context keys a wake-up inherits from its turn, as they are named
#: there: `oc8.websearch.service.RUN_CONTEXT_KEY` and
#: `oc8.agent.control_tools.FETCH_COUNT_KEY`.
_CARRIED = ("web_search", "url_fetches")


def turn_snapshot(context: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The turn facts to carry onto a sub-run, or None when there are none.
    A sub-run that already carries a snapshot (a chain several hops deep)
    passes that one on unchanged."""
    ctx = context or {}
    carried = ctx.get(CHAT_TURN_KEY)
    if isinstance(carried, dict):
        return dict(carried)
    snap = {k: ctx[k] for k in _CARRIED if ctx.get(k) not in (None, False, 0)}
    if ctx.get("contains_restricted"):
        # A restricted turn's wake-up continues restricted, and a search
        # query leaves the organisation: Web stays off for it.
        snap.pop("web_search", None)
    return snap or None


def wake_context(snapshot: Mapping[str, Any] | None, *, restricted: bool = False) -> dict[str, Any]:
    """The context keys a chat wake-up restores from the carried snapshot:
    Web only when the turn had it and the wake-up is not `restricted`, and
    the turn's fetch count."""
    snap = snapshot if isinstance(snapshot, Mapping) else {}
    out: dict[str, Any] = {}
    if snap.get("web_search") is True and not restricted:
        out["web_search"] = True
    fetches = snap.get("url_fetches")
    if isinstance(fetches, int) and fetches > 0:
        out["url_fetches"] = fetches
    return out
