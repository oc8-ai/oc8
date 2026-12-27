"""The mails of a member's own mailbox for the company overview
(`oc8.world.own.contract`), read over IMAP with that member's own login."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from own.mail import Mail


def _is_imap(values: Mapping[str, Any]) -> bool:
    # As `mailbox.Account.from_fields`: a login from before there was a choice has none.
    return (str(values.get("incoming_protocol") or "").strip().lower() or "imap") == "imap"


def register(contrib: Any) -> None:
    contrib.add_own_feed("mail", Mail(), credential_type="mail_account", reads=_is_imap)
