"""A member's own appointments and mails: shown to nobody but them and their Oscar.

Only the modules here touch the tables (`models.world_own`): `store` writes, `read` is the
one that answers, `gone` deletes. Nothing of it gets into the shared map, a count or a
suggestion of it."""

from __future__ import annotations

import uuid
from typing import Final

_SYSTEM: Final = "oc8/personal"


def OWN_MARK(member_id: uuid.UUID) -> str:
    """What a run holds that was told of them (`data_rights.touched`): an entry that opens
    to this member alone. Not `oc8/oscar`: that one Oscar does not hand on with the work he
    delegates (`data_rights.pins`), and this has to go with it."""
    return f"{_SYSTEM}:member:{member_id}"


__all__ = ["OWN_MARK"]
