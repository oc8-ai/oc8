"""The authenticated caller."""

from __future__ import annotations

import uuid
from typing import Literal

from pydantic import BaseModel, Field

PrincipalKind = Literal["operator", "agent", "plugin"]


class Principal(BaseModel):
    """An authenticated operator, agent, or plugin, scoped to one tenant."""

    subject: str
    tenant_id: uuid.UUID
    role: str
    kind: PrincipalKind = "operator"
    scopes: list[str] = []
    #: The token's `email` claim, when the identity provider sends one. Display
    #: data copied onto `org_member.email`; never an identity -- `subject` is.
    email: str | None = None
    #: When the sign-in behind the token was made, in whole seconds (`authz.sign_in`). None
    #: for a caller without one: a run, a key, a token that does not say.
    started_at: int | None = Field(default=None, exclude=True, repr=False)
    #: The member oc8 issued the token to, by id. None for a token of anybody else's, and one
    #: from before 0.92.0: then the address alone says who it is.
    member_id: uuid.UUID | None = Field(default=None, exclude=True, repr=False)

    @property
    def is_agent(self) -> bool:
        return self.kind == "agent"
