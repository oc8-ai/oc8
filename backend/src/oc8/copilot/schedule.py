"""Validation for a Copilot follow-up (design §7a.4). Pure: no database, no
clock of its own -- `now` is passed in so a test can pin it.

Every rule here is enforced in code rather than asked of the model: a
recurring schedule without a time zone or an end is exactly the kind of
"sounds right" instruction that quietly runs at the wrong hour for ever."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import CroniterBadCronError

from oc8.triggers.zones import UnknownTimezone, next_fire_utc

MIN_INTERVAL = dt.timedelta(minutes=15)
MAX_HORIZON = dt.timedelta(days=366)
MAX_ACTIVE_FOLLOWUPS = 20


class FollowupRejected(ValueError):
    """A follow-up the tool refuses, with a sentence the model can act on."""


@dataclass(frozen=True)
class FollowupSpec:
    kind: Literal["once", "cron"]
    timezone: str
    run_at: dt.datetime | None
    cron_expression: str | None
    ends_at: dt.datetime | None


def _zone(name: str | None) -> ZoneInfo:
    if not name:
        raise FollowupRejected("a follow-up needs a time zone -- ask the member which one")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise FollowupRejected(
            f"unknown time zone {name!r} -- use an IANA name like Europe/Berlin"
        ) from exc


def _day(raw: str) -> dt.date | None:
    """The day `raw` names when it says no time."""
    try:
        return dt.date.fromisoformat(raw)
    except ValueError:
        return None


def _instant(raw: str | None, what: str, zone: ZoneInfo, *, ends: bool = False) -> dt.datetime:
    """Without an offset it is what the clock shows in `zone`: which offset that is on the
    day is not the model's to work out. `ends`: of a day its end is meant. Else a day alone
    is refused, as nobody said when on it."""
    if not raw:
        raise FollowupRejected(f"{what} is required")
    day = _day(raw)
    if day is not None and not ends:
        raise FollowupRejected(
            f"{what} needs a time of day too, such as {day.isoformat()}T09:00 -- ask the "
            "member when, unless they said"
        )
    try:
        if day is not None:
            value = dt.datetime.combine(day + dt.timedelta(days=1), dt.time())
        else:
            value = dt.datetime.fromisoformat(raw)
    except (ValueError, OverflowError) as exc:
        raise FollowupRejected(f"{what} must be an ISO-8601 timestamp") from exc
    if value.tzinfo is None:
        value = value.replace(tzinfo=zone)
    return value.astimezone(dt.UTC)


def next_fire(cron_expression: str, *, timezone: str, after: dt.datetime) -> dt.datetime:
    """The next fire strictly after `after`, reading the expression in `timezone`."""
    try:
        return next_fire_utc(cron_expression, timezone=timezone, after=after)
    except UnknownTimezone as exc:
        raise FollowupRejected(str(exc)) from exc
    except (CroniterBadCronError, ValueError) as exc:
        raise FollowupRejected(f"invalid cron expression: {exc}") from exc


def validate_followup(
    *,
    kind: str,
    timezone: str | None,
    run_at: str | None,
    cron_expression: str | None,
    ends_at: str | None,
    now: dt.datetime,
) -> FollowupSpec:
    zone = _zone(timezone)
    if kind == "once":
        at = _instant(run_at, "run_at", zone)
        if at <= now:
            raise FollowupRejected("run_at must be in the future")
        # Same floor as a recurring one: a follow-up rescheduling itself must
        # not become a faster loop than cron is allowed to be.
        if at < now + MIN_INTERVAL:
            raise FollowupRejected("a follow-up must be at least 15 minutes from now")
        if at - now > MAX_HORIZON:
            raise FollowupRejected("a follow-up can be at most one year out")
        return FollowupSpec("once", zone.key, at, None, None)
    if kind != "cron":
        raise FollowupRejected("kind must be 'once' or 'cron'")
    if not cron_expression:
        raise FollowupRejected("a recurring follow-up needs a cron expression")
    if not ends_at:
        raise FollowupRejected(
            "a recurring follow-up needs an end date -- ask the member until when"
        )
    end = _instant(ends_at, "ends_at", zone, ends=True)
    if end <= now:
        raise FollowupRejected("ends_at must be in the future")
    if end - now > MAX_HORIZON:
        raise FollowupRejected("a recurring follow-up can run at most one year")
    # Check the actual spacing of the next few fires, not the expression text:
    # "*/5" and "0,5,10 * * * *" are both too frequent, and only the fires say so.
    fire = next_fire(cron_expression, timezone=zone.key, after=now)
    for _ in range(5):
        following = next_fire(cron_expression, timezone=zone.key, after=fire)
        if following - fire < MIN_INTERVAL:
            raise FollowupRejected("a recurring follow-up must be at least 15 minutes apart")
        fire = following
    return FollowupSpec("cron", zone.key, None, cron_expression, end)
