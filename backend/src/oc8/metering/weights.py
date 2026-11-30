"""Per-model token weights for what the limits count.

A deployment that hosts models of very different cost may want a token of an
expensive one to use up more of an organisation's monthly allowance than a
token of a cheap one. It registers a weight per model at startup, and
`record_usage` books `ceil(tokens * weight)` as the counted tokens of every
call that model answered. Every limit sums those counted tokens (the monthly
budget of an organisation or a department, the monthly limit of a provider),
so a weight of 3 uses the allowance up three times as fast.

Cost is a different question (price x tokens actually sent), so a weighted
record also keeps the provider's own counts (`raw_tokens_in`,
`raw_tokens_out`) and every cost figure is computed from those.

The key is the model id of the call as configured: `ModelConfig.model` of the
model that answered -- after Auto picked a tier or a fallback took over, the
model that did answer, never `auto`. It is matched exactly: no provider
prefix, no case folding, no trimming. A model that is not registered, and
every model while nothing is registered, has weight 1.0.

Every runtime resolves an Auto model to one of its tiers before it calls a
provider, so a usage record never names Auto itself. Should one ever do so
(provider `auto`), which model answered is unknown: `record_usage` then
counts the call at the highest registered weight and logs a warning, instead
of letting it through at 1.

A weight is at least 1: the hook makes a model count for more, never for
less than the provider billed. It is at most `MAX_MODEL_TOKEN_WEIGHT`.

What a weight does not reach. The key is a configured model id, so an
organisation that may add models of its own can add the same model under
another id or another provider and have it count once: weights are a control
only where the deployment decides which models an organisation can use. The
per-run token limit (`agent_max_run_tokens`) counts the provider's tokens,
not the weighted ones. A budget set in money is converted with the reference
model's weight (`oc8.metering.budget.convert_dollars_to_tokens`), so it
still allows about the budgeted spend.

The registry is process-wide and holds no database state, like
`oc8.licensing.plan.set_plan_info_provider`. Register the same weights in
EVERY process that books usage -- the API, the worker and the LLM gateway --
or the calls a process without them makes are counted once. A weight applies
to records written after it was registered; records already written are
immutable and keep what they counted.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from decimal import Decimal

#: The largest weight accepted. Far above any real price ratio between two
#: models; a larger number is a mistake (a price, a token count), and would
#: use up an allowance with one call.
MAX_MODEL_TOKEN_WEIGHT = 1000

_weights: dict[str, float] = {}


def set_model_token_weights(weights: Mapping[str, float] | None) -> None:
    """Register (or, with None, clear) the weight of each model id. Replaces
    the whole registry. Raises ValueError, changing nothing, for a model id
    that is empty or has surrounding whitespace, and for a weight that is not
    a finite number from 1 to `MAX_MODEL_TOKEN_WEIGHT`."""
    checked: dict[str, float] = {}
    for model, weight in (weights or {}).items():
        if not isinstance(model, str) or not model or model != model.strip():
            raise ValueError(f"token weight for an invalid model id: {model!r}")
        # bool is an int to Python; True as a weight is a mistake, not 1.
        if isinstance(weight, bool) or not isinstance(weight, int | float):
            raise ValueError(f"token weight of {model!r} is not a number: {weight!r}")
        try:
            in_range = math.isfinite(weight) and 1 <= weight <= MAX_MODEL_TOKEN_WEIGHT
        except OverflowError:  # an int too large for a float
            in_range = False
        if not in_range:
            raise ValueError(
                f"token weight of {model!r} must be a finite number from 1 to "
                f"{MAX_MODEL_TOKEN_WEIGHT}"
            )
        checked[model] = float(weight)
    global _weights
    _weights = checked


def get_model_token_weight(model: str) -> float:
    """The weight of `model` (exact match), 1.0 when none is registered."""
    return _weights.get(model, 1.0)


def highest_model_token_weight() -> float:
    """The largest registered weight, 1.0 when none is registered: what a
    call counts at when the model that answered it is not known."""
    return max(_weights.values(), default=1.0)


def weighted_tokens(tokens: int, weight: float) -> int:
    """`ceil(tokens * weight)`, computed in decimal: the float product of
    100 and 1.1 is 110.00000000000001, and rounding that up would count a
    token nobody used."""
    if weight == 1.0:
        return tokens
    return math.ceil(Decimal(tokens) * Decimal(repr(weight)))
