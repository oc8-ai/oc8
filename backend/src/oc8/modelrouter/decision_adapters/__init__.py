"""Decision provider adapters. They answer typed questions (`oc8.decide.types`)
and are registered in `oc8.modelrouter.registry.DECISION_PROVIDERS`, apart
from the chat providers, so a chat path can never pick one."""

from oc8.decide.types import DecisionAdapter

__all__ = ["DecisionAdapter"]
