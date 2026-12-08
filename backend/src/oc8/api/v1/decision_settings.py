"""The confidence each decision purpose needs (`oc8.decide`): below it, a
decision model's answer is asked again of the LLM, or, where there is no LLM
step (Auto's complexity estimate), not trusted.

One row per purpose (`oc8.decide.service.PURPOSES`), each 0.5-0.99, default
0.8. PUT replaces the whole setting: an omitted purpose, or ``null``, goes
back to its default. Kept in `Organization.settings["decision_thresholds"]`
(no migration), next to the decision model, and changed by whoever may
choose that model (`model:manage`).
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import Field, StrictFloat, field_validator

from oc8 import models as m
from oc8.api.deps import CurrentPrincipal, DbSession, require_permission
from oc8.audit import append_event
from oc8.authz.permissions import MANAGE, MODEL, VIEW, perm
from oc8.decide.service import (
    DEFAULT_THRESHOLD,
    MAX_THRESHOLD,
    MIN_THRESHOLD,
    PURPOSES,
    THRESHOLDS_KEY,
    stored_thresholds,
)
from oc8.schemas.base import CamelModel

router = APIRouter()

_Threshold = Annotated[StrictFloat, Field(ge=MIN_THRESHOLD, le=MAX_THRESHOLD)]


class DecisionThreshold(CamelModel):
    purpose: str
    #: What `decide()` uses now: the override, else the default.
    value: float
    default: float
    overridden: bool


class DecisionThresholds(CamelModel):
    thresholds: list[DecisionThreshold]
    min: float = MIN_THRESHOLD
    max: float = MAX_THRESHOLD


class DecisionThresholdsWrite(CamelModel):
    #: Purpose -> threshold; ``null`` or omitted is the default.
    thresholds: dict[str, _Threshold | None] = Field(default_factory=dict)

    @field_validator("thresholds")
    @classmethod
    def _known_purposes(cls, value: dict[str, float | None]) -> dict[str, float | None]:
        unknown = sorted(set(value) - set(PURPOSES))
        if unknown:
            raise ValueError(f"unknown decision purpose(s): {', '.join(unknown)}")
        return value


async def _organization(
    db: DbSession, principal: CurrentPrincipal, *, for_update: bool = False
) -> m.Organization:
    """The caller's organisation. `for_update` locks its row and reads it
    afresh: the settings are written back whole, so a concurrent change to
    another key must not be overwritten with what was read before it."""
    organization = await db.get(
        m.Organization,
        principal.tenant_id,
        with_for_update=for_update,
        populate_existing=for_update,
    )
    if organization is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "organization not found")
    return organization


def _stored(organization: m.Organization) -> DecisionThresholds:
    overrides = stored_thresholds(organization.settings or {})
    return DecisionThresholds(
        thresholds=[
            DecisionThreshold(
                purpose=purpose,
                value=overrides.get(purpose, DEFAULT_THRESHOLD),
                default=DEFAULT_THRESHOLD,
                overridden=purpose in overrides,
            )
            for purpose in PURPOSES
        ]
    )


@router.get(
    "/settings/decision-thresholds",
    response_model=DecisionThresholds,
    dependencies=[Depends(require_permission(perm(MODEL, VIEW)))],
)
async def get_decision_thresholds(db: DbSession, principal: CurrentPrincipal) -> DecisionThresholds:
    return _stored(await _organization(db, principal))


@router.put(
    "/settings/decision-thresholds",
    response_model=DecisionThresholds,
    dependencies=[Depends(require_permission(perm(MODEL, MANAGE)))],
)
async def put_decision_thresholds(
    body: DecisionThresholdsWrite, db: DbSession, principal: CurrentPrincipal
) -> DecisionThresholds:
    organization = await _organization(db, principal, for_update=True)
    overrides = {purpose: v for purpose, v in body.thresholds.items() if v is not None}
    # jsonb: replaced whole, or SQLAlchemy never notices the mutation.
    organization.settings = {**(organization.settings or {}), THRESHOLDS_KEY: overrides}
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=None,
        category="admin",
        action="organization.settings.updated",
        resource={
            "organization_id": str(organization.id),
            "by": principal.subject,
            THRESHOLDS_KEY: overrides,
        },
        principal=principal,
    )
    await db.commit()
    return _stored(organization)
