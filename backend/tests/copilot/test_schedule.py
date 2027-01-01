from __future__ import annotations

import datetime as dt

import pytest

from oc8.copilot.schedule import (
    FollowupRejected,
    FollowupSpec,
    next_fire,
    validate_followup,
)

NOW = dt.datetime(2026, 10, 5, 7, 0, tzinfo=dt.UTC)


def test_recurring_needs_timezone() -> None:
    with pytest.raises(FollowupRejected, match="time zone"):
        validate_followup(
            kind="cron",
            timezone=None,
            run_at=None,
            cron_expression="0 9 * * 1-5",
            ends_at="2026-10-31T00:00:00+01:00",
            now=NOW,
        )


def test_recurring_needs_end() -> None:
    with pytest.raises(FollowupRejected, match="end date"):
        validate_followup(
            kind="cron",
            timezone="Europe/Berlin",
            run_at=None,
            cron_expression="0 9 * * 1-5",
            ends_at=None,
            now=NOW,
        )


def test_unknown_timezone_rejected() -> None:
    with pytest.raises(FollowupRejected, match="time zone"):
        validate_followup(
            kind="once",
            timezone="Mars/Olympus",
            run_at="2026-10-06T09:00:00+02:00",
            cron_expression=None,
            ends_at=None,
            now=NOW,
        )


@pytest.mark.parametrize(
    ("said", "meant"),
    [
        ("2026-10-24T09:00", dt.datetime(2026, 10, 24, 7, tzinfo=dt.UTC)),
        # The clocks were changed that night.
        ("2026-10-25T09:00", dt.datetime(2026, 10, 25, 8, tzinfo=dt.UTC)),
        ("2026-10-25T09:00+02:00", dt.datetime(2026, 10, 25, 7, tzinfo=dt.UTC)),
    ],
)
def test_a_time_without_an_offset_is_of_the_zone(said: str, meant: dt.datetime) -> None:
    spec = validate_followup(
        kind="once",
        timezone="Europe/Berlin",
        run_at=said,
        cron_expression=None,
        ends_at=None,
        now=NOW,
    )
    assert spec.run_at == meant


def test_interval_below_fifteen_minutes_rejected() -> None:
    with pytest.raises(FollowupRejected, match="15 minutes"):
        validate_followup(
            kind="cron",
            timezone="UTC",
            run_at=None,
            cron_expression="*/5 * * * *",
            ends_at="2026-10-06T00:00:00+00:00",
            now=NOW,
        )


def test_end_beyond_a_year_rejected() -> None:
    with pytest.raises(FollowupRejected, match="one year"):
        validate_followup(
            kind="cron",
            timezone="UTC",
            run_at=None,
            cron_expression="0 9 * * *",
            ends_at="2027-12-01T00:00:00+00:00",
            now=NOW,
        )


def test_once_in_the_past_rejected() -> None:
    with pytest.raises(FollowupRejected, match="future"):
        validate_followup(
            kind="once",
            timezone="UTC",
            run_at="2026-10-01T09:00:00+00:00",
            cron_expression=None,
            ends_at=None,
            now=NOW,
        )


def test_next_fire_respects_timezone() -> None:
    # 09:00 Berlin on a Monday in CEST (UTC+2) is 07:00 UTC.
    after = dt.datetime(2026, 10, 5, 6, 0, tzinfo=dt.UTC)  # Monday 08:00 Berlin
    assert next_fire("0 9 * * 1-5", timezone="Europe/Berlin", after=after) == dt.datetime(
        2026, 10, 5, 7, 0, tzinfo=dt.UTC
    )


def test_valid_recurring_spec() -> None:
    spec = validate_followup(
        kind="cron",
        timezone="Europe/Berlin",
        run_at=None,
        cron_expression="0 9 * * 1-5",
        ends_at="2026-10-31T00:00:00+01:00",
        now=NOW,
    )
    assert spec.kind == "cron" and spec.ends_at is not None and spec.ends_at.tzinfo is not None


def test_once_sooner_than_fifteen_minutes_rejected() -> None:
    # A chain of single re-checks must not tick faster than a recurring one.
    def once(at: dt.datetime) -> None:
        validate_followup(
            kind="once",
            timezone="UTC",
            run_at=at.isoformat(),
            cron_expression=None,
            ends_at=None,
            now=NOW,
        )

    with pytest.raises(FollowupRejected, match="15 minutes"):
        once(NOW + dt.timedelta(minutes=14, seconds=59))
    once(NOW + dt.timedelta(minutes=15))


def _cron(ends_at: str, now: dt.datetime, zone: str = "Europe/Berlin") -> FollowupSpec:
    return validate_followup(
        kind="cron",
        timezone=zone,
        run_at=None,
        cron_expression="0 9 * * *",
        ends_at=ends_at,
        now=now,
    )


def test_a_day_it_ends_on_is_meant_to_its_end() -> None:
    now = dt.datetime(2026, 10, 5, 7, tzinfo=dt.UTC)
    # Its last second, on the day the clocks went back and in summer time.
    assert _cron("2026-10-25", now).ends_at == dt.datetime(2026, 10, 25, 22, 59, 59, tzinfo=dt.UTC)
    assert _cron("2026-10-20", now).ends_at == dt.datetime(2026, 10, 20, 21, 59, 59, tzinfo=dt.UTC)
    # "Until today" is still to come.
    assert _cron("2026-10-05", now).ends_at == dt.datetime(2026, 10, 5, 21, 59, 59, tzinfo=dt.UTC)
    assert _cron("20261020", now).ends_at == dt.datetime(2026, 10, 20, 21, 59, 59, tzinfo=dt.UTC)
    assert _cron("2026-10-20T00:00", now).ends_at == dt.datetime(2026, 10, 19, 22, tzinfo=dt.UTC)


def test_a_midnight_schedule_does_not_fire_on_the_day_after_its_last() -> None:
    now = dt.datetime(2026, 10, 5, 7, tzinfo=dt.UTC)
    spec = validate_followup(
        kind="cron",
        timezone="Europe/Berlin",
        run_at=None,
        cron_expression="0 0 * * *",
        ends_at="2026-10-20",
        now=now,
    )
    after = dt.datetime(2026, 10, 19, 22, tzinfo=dt.UTC)
    assert spec.ends_at is not None and after < spec.ends_at
    assert next_fire("0 0 * * *", timezone="Europe/Berlin", after=after) > spec.ends_at


@pytest.mark.parametrize("said", ["2026-10-06", "20261006", "2026-W41-2"])
def test_a_day_alone_is_no_time_to_come_back_at(said: str) -> None:
    with pytest.raises(FollowupRejected, match="time"):
        validate_followup(
            kind="once",
            timezone="Europe/Berlin",
            run_at=said,
            cron_expression=None,
            ends_at=None,
            now=dt.datetime(2026, 10, 5, 7, tzinfo=dt.UTC),
        )
