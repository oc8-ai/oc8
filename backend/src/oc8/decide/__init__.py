"""Decision models: typed yes/no, choice and score questions answered with a
confidence, by a decision model or the tenant's LLM.

`oc8.decide.types` holds the question and answer types and their validation;
the provider adapters live in `oc8.modelrouter.decision_adapters`; `decide`
(`oc8.decide.service`) is the one entry point for callers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from oc8.decide.service import decide

__all__ = ["decide"]


def __getattr__(name: str) -> Any:
    # Lazy: the model router imports `oc8.decide.types`, and `service` imports
    # the router, so importing `service` here eagerly would be circular.
    if name == "decide":
        from oc8.decide.service import decide

        return decide
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
