"""The cursor against a system that changes while it is read: nothing is lost."""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass, field

import pytest

from oc8.world.position import MOST_TAKEN, OutOfOrder, Position, second

FORMAT = "%Y-%m-%d %H:%M:%S"
SIZE = 10
T = 1_800_000_000


@dataclass
class Table:
    """Record id -> change time."""

    rows: dict[int, int] = field(default_factory=dict)
    read: list[int] = field(default_factory=list)
    pages: int = 0
    #: Runs between finding a page and reading it.
    race: Callable[[list[int]], None] | None = None

    def page(self, position: Position) -> tuple[list[tuple[str, int]], int]:
        import datetime as dt

        def at(text: str) -> int:
            return second(dt.datetime.strptime(text, FORMAT).replace(tzinfo=dt.UTC))

        where = position.where("w", FORMAT)
        plain: list[list[object]] = []
        either: list[list[object]] = []
        items = iter(where)
        for item in items:
            if item == "|":
                either = [next(items), next(items)]
            else:
                plain.append(item)

        def meets(id_: int, test: list[object]) -> bool:
            name, operator, to = test
            if to is False:
                return True
            value = id_ if name == "id" else self.rows[id_]
            if operator == "not in":
                return value not in to  # type: ignore[operator]
            wanted = at(to) if name == "w" else to  # type: ignore[arg-type]
            assert isinstance(wanted, int)
            return {">=": value >= wanted, "<": value < wanted, ">": value > wanted}[str(operator)]

        found = [
            id_
            for id_ in self.rows
            if all(meets(id_, test) for test in plain)
            and (not either or any(meets(id_, test) for test in either))
        ]
        by_id = position.order("w") == "id"
        found.sort(key=lambda id_: id_ if by_id else (self.rows[id_], id_))
        total, found = len(found), found[:SIZE]
        if self.race is not None:
            self.race(found)
        self.pages += 1
        self.read += found
        return [(str(id_), self.rows[id_]) for id_ in found], total


def round_(table: Table, position: Position, *, now: int, most: int = 10_000) -> Position:
    """A whole round, each position as it comes back from the database."""
    import json

    for _ in range(most):
        page, total = table.page(position)
        position = position.after(page, total=total, size=SIZE, now=now)
        position = Position.load(json.loads(json.dumps(position.dump())))
        if position.long:
            position = position.limited(max(table.rows.values()), now)
        if position.settled:
            return position
    raise AssertionError("the round does not end")


@pytest.mark.parametrize("count", [0, 1, 9, 10, 11, 20, 21, 250, 2500])
def test_equal_times_lose_nothing(count: int) -> None:
    table = Table(dict.fromkeys(range(1, count + 1), T))
    position = round_(table, Position(), now=T + 9)
    assert set(table.read) == set(table.rows)
    # Nothing is read for ever either: a few pages twice at most.
    assert table.pages <= count // SIZE + 10
    assert position == Position() if not count else (position.at or 0) >= T


def test_a_bulk_is_looked_back_at_once_and_then_left_alone() -> None:
    table = Table(dict.fromkeys(range(1, MOST_TAKEN + 500), T))
    position = round_(table, Position(), now=T + 9)
    # Stored late, with a time from before.
    table.rows[90_001] = T - 60
    table.read.clear()
    position = round_(table, position, now=T + 300)
    assert 90_001 in table.read
    table.pages = 0
    position = round_(table, position, now=T + 600)
    assert table.pages == 1
    table.rows[90_002] = T + 700
    table.read.clear()
    round_(table, position, now=T + 900)
    assert 90_002 in table.read


@pytest.mark.parametrize("count", [3, 50, 490])
def test_every_round_looks_back(count: int) -> None:
    table = Table(dict.fromkeys(range(1, count + 1), T))
    position = round_(table, Position(), now=T + 9)
    for n in range(1, 6):
        table.rows[9000 + n] = T - 100
        table.read.clear()
        table.pages = 0
        position = round_(table, position, now=T + 300 * n)
        assert 9000 + n in table.read
        assert table.pages <= count // SIZE + 10
    table.rows[1] = T + 1  # one of those already taken
    table.read.clear()
    round_(table, position, now=T + 3000)
    assert 1 in table.read


def test_a_record_that_changes_while_its_page_is_read_hides_no_other() -> None:
    table = Table({n: T + n for n in range(1, 101)})
    raced: list[int] = []

    def last_of_the_page(found: list[int]) -> None:
        if table.pages == 1:
            table.rows[found[-1]] = T + 1000
            raced.append(found[-1])

    table.race = last_of_the_page
    round_(table, Position(), now=T + 1001)
    assert raced and set(table.read) == set(table.rows)


def test_a_time_in_the_future_hides_nothing() -> None:
    table = Table({1: T, 2: T + 10**6})
    position = round_(table, Position(), now=T + 10)
    table.rows[3] = T + 60
    table.read.clear()
    round_(table, position, now=T + 300)
    assert 3 in table.read


def test_a_system_that_keeps_no_order_or_filter_is_noticed() -> None:
    first = Position().limited(T + 900, T + 999)
    first = first.after([("1", T), ("2", T + 200)], total=9, size=2, now=T + 999)
    for page in (
        [("3", T), ("4", T + 300)],
        [("2", T + 200), ("4", T + 300)],
        [("5", T + 400), ("4", T + 300)],
    ):
        with pytest.raises(OutOfOrder):
            first.after(page, total=7, size=2, now=T + 999)
    walk = Position(T, behind=True, limit=T, walk="7")
    for page in ([("7", T), ("8", T)], [("9", T), ("8", T)]):
        with pytest.raises(OutOfOrder):
            walk.after(page, total=7, size=2, now=T + 999)


def test_a_whole_page_changed_while_it_was_read_skips_nothing() -> None:
    table = Table({n: T + n for n in range(1, 101)})

    def all_of_them(found: list[int]) -> None:
        if table.pages == 3:
            table.rows |= dict.fromkeys(found, T + 1000)

    table.race = all_of_them
    round_(table, Position(), now=T + 1001)
    assert set(table.read) == set(table.rows)


def test_deleted_meanwhile_costs_a_page_and_no_more() -> None:
    table = Table({n: T + n for n in range(1, 101)})

    def delete(found: list[int]) -> None:
        if table.pages == 2:
            for gone in (55, 56, 57):
                table.rows.pop(gone)

    table.race = delete
    round_(table, Position(), now=T + 1001)
    assert set(table.rows) <= set(table.read)


@pytest.mark.parametrize("seed", range(120))
def test_nothing_is_lost_whatever_happens_meanwhile(seed: int) -> None:
    """Records are made, changed and deleted before and while pages are read,
    many of them in one second. After a quiet round every version was read."""
    chance = random.Random(seed)
    clock = T
    table = Table({n: T - chance.choice([0, 0, 0, 5, 300, 9999]) for n in range(1, 120)})
    seen: dict[int, int] = {}

    def happen(found: list[int]) -> None:
        nonlocal clock
        clock += chance.choice([0, 0, 1, 40])
        for _ in range(chance.choice([0, 0, 1, 3])):
            table.rows[chance.choice([*table.rows, *found])] = clock
        if chance.random() < 0.3:
            for _ in range(chance.choice([1, 25])):
                table.rows[max(table.rows) + 1] = clock
        if chance.random() < 0.1 and (gone := chance.choice(list(table.rows))) not in found:
            table.rows.pop(gone)

    position = Position()
    for quiet in (False, False, False, True, True):
        table.race = None if quiet else happen
        for _ in range(500):
            try:
                page, total = table.page(position)
                position = position.after(page, total=total, size=SIZE, now=clock)
            except OutOfOrder:
                assert not quiet
                position = Position()
                continue
            seen |= {int(id_): at for id_, at in page}
            if position.long:
                position = position.limited(max(table.rows.values()), clock)
            if position.settled:
                break
        else:
            raise AssertionError("the round does not end")
        clock += 300
    assert {id_: seen.get(id_) for id_ in table.rows} == table.rows
