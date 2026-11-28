"""What an embedding deployment tells the Copilot about an organisation's plan.

A deployment that sells plans (a hosted offering) knows each organisation's
plan, its quotas and what it includes; Community does not. Such a deployment
registers a provider at startup in every process that runs agents (API and
worker), and the Copilot's `platform_info` tool reports what it returns (spec
§11.4 of the chat experience). With none registered there is no plan block,
and the tool says where plan details are found instead.

The provider has a 3 s budget (`PLAN_INFO_TIMEOUT_S`): a slower call, or one
that raises, is given up on, logged with the organisation's id only, and the
tool answers as if no plan were known -- it never fails the Copilot's turn.
What it returns is text from outside oc8 placed in front of the model, so it
is kept short and on one line: `plan_name` and each feature go through
`oc8.runtime.fencing.one_line` (a feature at most `MAX_FEATURE_CHARS`, at
most `MAX_FEATURES` of them), and a `pricing_url` that is not https is
dropped.

Modelled on `set_entitlements_resolver`, but keyed by organisation, not by
caller: an agent run has no principal, and every member of an organisation
has the same plan.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field

#: Seconds `platform_info` waits for the provider before it answers without
#: a plan.
PLAN_INFO_TIMEOUT_S = 3.0
#: At most this many features are shown, each cut to MAX_FEATURE_CHARS.
MAX_FEATURES = 12
MAX_FEATURE_CHARS = 200


@dataclass(frozen=True)
class PlanInfo:
    """One organisation's plan, as far as the Copilot may tell its members.

    `limits` are the plan's quotas by name (e.g. `tokens_per_month`), shown
    only to members who may view the budget, like `licence_count`.
    `features` are short, human-readable lines; `pricing_url` is where the
    plans are compared (https only). `edition_label` is the name of what the
    organisation runs (e.g. "oc8 Cloud Team"), shown as its Edition; None
    leaves the Edition line out. Everything else is shown to any member."""

    plan_code: str
    plan_name: str
    limits: Mapping[str, int] = field(default_factory=dict)
    licence_count: int | None = None
    resets_at: dt.datetime | None = None
    features: Sequence[str] = ()
    pricing_url: str | None = None
    edition_label: str | None = None


type PlanInfoProvider = Callable[[uuid.UUID], Awaitable[PlanInfo | None]]

_provider: PlanInfoProvider | None = None


def set_plan_info_provider(provider: PlanInfoProvider | None) -> None:
    """Register (or, with None, clear) the provider `platform_info` asks for
    an organisation's plan. It is called with the organisation's id and
    returns None when it knows no plan for it."""
    global _provider
    _provider = provider


def get_plan_info_provider() -> PlanInfoProvider | None:
    return _provider
