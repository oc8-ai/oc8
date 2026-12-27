"""A member's own Outlook calendar and mails for the company overview
(`oc8.world.own.contract`), read with that member's own Microsoft sign-in."""

from __future__ import annotations

from typing import Any

from own.calendar import Calendar
from own.mail import Mail


def register(contrib: Any) -> None:
    # What today's sign-in asks for, and what one with less may have.
    contrib.add_own_feed(
        "calendar",
        Calendar(),
        provider="microsoft",
        needs_scopes=("Calendars.ReadWrite", "Calendars.Read"),
    )
    contrib.add_own_feed(
        "mail",
        Mail(),
        provider="microsoft",
        needs_scopes=("Mail.ReadWrite", "Mail.Read", "Mail.ReadBasic"),
    )
