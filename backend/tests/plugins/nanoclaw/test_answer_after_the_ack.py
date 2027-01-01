"""The harness acks a turn first and writes its message second, and it acks as well when
it is about to ask for the same answer again. So `completed` is not the end of a run.

Nothing here depends on real time: the run asks `cancel_check` once per poll, and each poll
plays the next step of the script before the adapter reads anything and moves the run's
clock on by the 2 s of a poll. The transcript lines have the shape the pinned CLI writes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from oc8 import models as m
from tests.conftest import AppSessionFactory
from tests.plugins.nanoclaw.test_runtime import (
    _AGENT_CONTAINER,
    _INBOUND,
    _OUTBOUND,
    FakeDriver,
    _agent_and_run,
    _plugin_path,  # noqa: F401 -- the autouse fixture that makes `runtime` this capa's
    _say,
    _task_message_id,
)

pytestmark = pytest.mark.asyncio

INTERIM = "Ich schaue nach."
FINAL = "Es sind 17 Leads."
#: What a run ends with that sent the one by tool and closed with the other.
BOTH = f"{INTERIM}\n\n{FINAL}"
FETCHED = f"[von oc8 nachgereicht] {FINAL}"
WRAPPED = f'<message to="operator">{FINAL}</message>'
REMINDER = (
    "<system>Your response was not delivered — it was not wrapped in "
    '<message to="name">...</message> blocks.</system>'
)


class World(FakeDriver):
    """The container's side, moved by hand."""

    def __init__(self, root: str) -> None:
        super().__init__(root)
        self.session = ""
        self.now = 0.0
        self.gone = asyncio.Event()
        self.at_teardown: Callable[[], None] | None = None

    def _play_container(self, session: str) -> None:
        self.session = session
        open(f"{session}/.heartbeat", "w").close()

    async def wait(self, handle: Any, timeout_s: float = 0) -> int:
        if handle.container_id == _AGENT_CONTAINER:
            await self.gone.wait()
        return 0

    async def teardown(self, handle: Any) -> None:
        if handle.container_id == _AGENT_CONTAINER and self.at_teardown is not None:
            self.at_teardown()
        await super().teardown(handle)

    def says(self, seq: int, text: str) -> None:
        _say(self.session, seq=seq, text=text)

    def acks(self) -> None:
        with sqlite3.connect(f"{self.session}/outbound.db") as conn:
            conn.execute(
                "INSERT OR REPLACE INTO processing_ack VALUES (?, 'completed', 't')",
                (_task_message_id(self.session),),
            )

    def writes(self, *lines: dict[str, Any] | str, to: str = "s.jsonl") -> None:
        file = Path(self.session) / "claude-home" / "projects" / "-workspace-agent" / to
        file.parent.mkdir(parents=True, exist_ok=True)
        with file.open("a", encoding="utf-8") as fh:
            for line in lines:
                fh.write((line if isinstance(line, str) else json.dumps(line)) + "\n")


def prompt(text: str) -> dict[str, Any]:
    return {"type": "user", "message": {"role": "user", "content": text}}


def turn(*parts: dict[str, Any], stop: str = "end_turn") -> dict[str, Any]:
    return {"type": "assistant", "message": {"content": list(parts), "stop_reason": stop}}


def text(said: str) -> dict[str, Any]:
    return {"type": "text", "text": said}


def by_tool(said: str, id_: str = "a") -> dict[str, Any]:
    call = {"to": "operator", "text": said}
    return turn(
        {"type": "tool_use", "id": id_, "name": "mcp__nanoclaw__send_message", "input": call},
        stop="tool_use",
    )


def api_error(said: str) -> dict[str, Any]:
    line = turn(text(said), stop="stop_sequence")
    line["isApiErrorMessage"] = True
    line["message"]["model"] = "<synthetic>"
    return line


#: The CLI's own, where a torn-down leg is picked up.
FILLER = turn(text("No response requested."), stop="stop_sequence")
FILLER["message"]["model"] = "<synthetic>"
TOOL = turn({"type": "tool_use", "name": "mcp__oc8__search_records"}, stop="tool_use")
TOOL_RESULT = {
    "type": "user",
    "message": {"content": [{"type": "tool_result", "content": "streng geheim"}]},
}
#: What the harness answers to `by_tool` for a name it does not know.
REFUSED = {
    "type": "user",
    "message": {
        "content": [
            {"type": "tool_result", "tool_use_id": "a", "is_error": True, "content": "Error: ?"}
        ]
    },
}
THOUGHT = {"type": "thinking", "thinking": "Der Kunde nervt."}

Step = Callable[[World], object]


@dataclass
class Outcome:
    status: str
    output: str
    feed: list[str]
    polls: int
    left: list[Step] = field(default_factory=list)


Run = Callable[..., Any]


@pytest.fixture
def play(app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Run:
    async def _play(
        *steps: Step,
        cancel_at: int | None = None,
        on_poll: Callable[[Any, uuid.UUID, int], Any] | None = None,
        before: Step | None = None,
        leftover: Step | None = None,
    ) -> Outcome:
        world = World(str(tmp_path))
        monkeypatch.setattr("runtime.runtime.get_sandbox_driver", lambda: world)
        monkeypatch.setattr("runtime.runtime.SESSION_ROOT_OVERRIDE", str(tmp_path))
        monkeypatch.setattr("runtime.runtime._POLL_SECONDS", 0.0)
        clock = SimpleNamespace(monotonic=lambda: world.now, time=time.time)
        monkeypatch.setattr("runtime.runtime.time", clock)
        left = list(steps)
        polls = 0

        tenant = uuid.uuid4()
        async with app_session(tenant) as db:
            agent, run_id = await _agent_and_run(db, tenant)

            async def poll() -> bool:
                nonlocal polls
                polls += 1
                assert polls < 500, "the run never ends"
                world.now += 2.0
                if left:
                    left.pop(0)(world)
                    await asyncio.sleep(0)  # an exit is seen by whoever waits for it
                if on_poll is not None:
                    await on_poll(db, run_id, polls)
                return cancel_at == polls

            if before is not None:
                original = world.provision

                async def provision(spec: Any) -> Any:
                    mounts = [x.host_path for x in spec.mounts if x.container_path == "/workspace"]
                    if not mounts:
                        handle = await original(spec)
                        world.session = spec.mounts[0].host_path
                        before(world)
                        return handle
                    return await original(spec)

                world.provision = provision  # type: ignore[method-assign]

            if leftover is not None:
                removed = world.remove_leftovers

                async def remove(run_id: str, folder: str) -> None:
                    # The first call finds no session yet; make it one of a later leg.
                    world.session = folder
                    os.makedirs(folder, exist_ok=True)
                    for name, schema in (("inbound", _INBOUND), ("outbound", _OUTBOUND)):
                        sqlite3.connect(f"{folder}/{name}.db").executescript(schema)
                    leftover(world)
                    await removed(run_id, folder)

                world.remove_leftovers = remove  # type: ignore[method-assign]

            from runtime.runtime import NanoclawRuntime

            result = await NanoclawRuntime().execute(
                db,
                agent=agent,
                task_text="Wie viele Leads?",
                tenant_id=tenant,
                run_id=run_id,
                cancel_check=poll,
            )
            rows = await db.execute(
                m.ActivityEvent.__table__.select()
                .where(m.ActivityEvent.agent_id == agent.id)
                .order_by(m.ActivityEvent.ts, m.ActivityEvent.id)
            )
            feed = [row.message for row in rows]
        return Outcome(result.status, result.output, feed, polls, left)

    return _play


def begins(w: World) -> None:
    """A task, a note to the operator by tool, and the model still at work."""
    w.says(1, INTERIM)
    w.writes(prompt("Wie viele Leads?"), by_tool(INTERIM), TOOL_RESULT)


def ends_wrapped(w: World) -> None:
    w.writes(turn(text(WRAPPED)))
    w.acks()


def nothing(w: World) -> None:
    pass


async def test_a_poll_between_the_ack_and_its_message_waits_for_the_message(play: Run) -> None:
    got = await play(begins, ends_wrapped, lambda w: w.says(3, FINAL))
    assert (got.status, got.output) == ("done", BOTH)
    assert [x for x in got.feed if x in (INTERIM, FINAL)] == [INTERIM, FINAL]
    assert got.polls == 3, "and ends with it"


async def test_a_transcript_that_reaches_the_disk_after_the_ack_is_waited_for(play: Run) -> None:
    """The result is there before its line is written. Over a second has been seen; as long
    as a message is waited for, its line is."""
    got = await play(
        begins,
        lambda w: w.acks(),
        nothing,
        nothing,
        lambda w: w.writes(turn(text(WRAPPED))),
        lambda w: w.says(3, FINAL),
    )
    assert (got.status, got.output) == ("done", BOTH)


async def test_message_and_ack_that_land_between_the_two_reads(
    play: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    import runtime.runtime as rt

    worlds: list[World] = []
    reads = 0

    def lands(real: Callable[..., Any]) -> Callable[..., Any]:
        def read(*a: Any, **k: Any) -> Any:
            nonlocal reads
            got = real(*a, **k)
            reads += 1
            if reads == 1:
                worlds[0].says(3, FINAL)
                ends_wrapped(worlds[0])
            return got

        return read

    monkeypatch.setattr(rt, "read_messages_out", lands(rt.read_messages_out))
    monkeypatch.setattr(rt, "ack_status", lands(rt.ack_status))
    got = await play(lambda w: (worlds.append(w), begins(w)))
    assert (got.status, got.output) == ("done", BOTH)
    assert got.feed.count(FINAL) == 1


async def test_a_forgotten_envelope_is_sent_again_and_that_one_is_the_answer(play: Run) -> None:
    got = await play(
        begins,
        lambda w: (w.writes(turn(text(FINAL))), w.acks()),
        lambda w: w.writes(prompt(REMINDER)),
        lambda w: w.writes(turn(THOUGHT, stop="tool_use"), TOOL, TOOL_RESULT),
        ends_wrapped,
        lambda w: w.says(3, FINAL),
    )
    assert (got.status, got.output) == ("done", BOTH)
    assert got.feed.count(FINAL) == 1
    assert got.left == []


async def test_an_answer_sent_by_tool_after_the_reminder_wins(play: Run) -> None:
    got = await play(
        begins,
        lambda w: (w.writes(turn(text("Fertig."))), w.acks()),
        lambda w: w.writes(prompt(REMINDER)),
        lambda w: (w.writes(by_tool(FINAL), TOOL_RESULT), w.says(3, FINAL)),
        lambda w: w.writes(turn(THOUGHT)),
    )
    assert (got.status, got.output) == ("done", FINAL)
    assert got.left == []


async def test_a_second_answer_without_an_envelope_is_taken_at_once(play: Run) -> None:
    """The harness reminds once; nothing more is coming."""
    got = await play(
        begins,
        lambda w: (w.writes(turn(text("17.")), prompt(REMINDER), turn(text(FINAL))), w.acks()),
    )
    assert (got.status, got.output) == ("done", f"{INTERIM}\n\n{FETCHED}")
    assert got.polls == 2


async def test_a_message_that_lands_after_the_wait_is_recorded_nowhere_twice(
    play: Run,
) -> None:
    def end(w: World) -> None:
        w.at_teardown = lambda: w.says(3, FINAL)
        ends_wrapped(w)

    got = await play(begins, end)
    assert (got.status, got.output) == ("done", f"{INTERIM}\n\n{FETCHED}")
    assert "<message" not in got.output
    assert [x for x in got.feed if FINAL in x] == []


@pytest.mark.parametrize("lines", [[], ["no json", '["a list"]', '{"type": "assistant"}']])
async def test_without_a_readable_transcript_the_ack_ends_the_run_as_before(
    play: Run, caplog: pytest.LogCaptureFixture, lines: list[str]
) -> None:
    with caplog.at_level(logging.WARNING, logger="oc8.plugin.nanoclaw_runtime.runtime"):
        got = await play(lambda w: (w.says(1, INTERIM), w.writes(*lines) if lines else 0, w.acks()))
    assert (got.status, got.output) == ("done", INTERIM)
    assert got.polls == 6, "not at once: it may only be late"
    assert len([r for r in caplog.records if "transcript" in r.message]) == 1


@pytest.mark.parametrize(
    ("last", "polls"),
    [
        ([turn(text("<internal>Der Kunde nervt.</internal>"))], 2),
        # The harness does send this one; oc8 never makes an answer of it.
        ([turn(text(f"<internal>{WRAPPED}</internal>"))], 7),
        ([turn(THOUGHT)], 7),
        ([], 7),
    ],
    ids=["only internal", "a message inside internal", "only a thought", "no line at all"],
)
async def test_a_run_that_ends_without_a_word_ends_with_what_it_sent(
    play: Run, last: list[dict[str, Any]], polls: int
) -> None:
    """Where the end of the turn is not to be seen, its line is waited for, but only so long."""
    got = await play(begins, lambda w: (w.writes(*last), w.acks()))
    assert (got.status, got.output, got.polls) == ("done", INTERIM, polls)


async def test_a_run_that_did_and_said_nothing_still_fails(play: Run) -> None:
    """No thought and no tool result makes up for it."""
    got = await play(lambda w: (w.writes(prompt("x"), TOOL, TOOL_RESULT, turn(THOUGHT)), w.acks()))
    assert (got.status, got.output) == ("failed", "the harness produced no message")


async def test_a_delivered_answer_ends_the_run_in_the_same_poll(play: Run) -> None:
    got = await play(begins, lambda w: (w.says(3, FINAL), ends_wrapped(w)))
    assert (got.status, got.output, got.polls) == ("done", BOTH, 2)


async def test_an_exit_ends_the_wait_after_a_last_read(play: Run) -> None:
    got = await play(begins, ends_wrapped, lambda w: w.gone.set())
    assert (got.status, got.output) == ("done", f"{INTERIM}\n\n{FETCHED}")
    assert got.polls == 3


async def test_a_message_written_just_before_the_exit_wins(
    play: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It lands between the poll's read and the look at the process."""
    import runtime.runtime as rt

    worlds: list[World] = []
    held = rt.NanoclawRuntime._held_for_approval

    async def then_it_lands(self: Any, *a: Any, **k: Any) -> Any:
        if worlds:
            worlds.pop().says(3, FINAL)
        return await held(self, *a, **k)

    monkeypatch.setattr(rt.NanoclawRuntime, "_held_for_approval", then_it_lands)
    got = await play(begins, ends_wrapped, lambda w: (w.gone.set(), worlds.append(w)))
    assert (got.status, got.output) == ("done", BOTH)
    assert got.feed.count(FINAL) == 1


async def test_a_cancel_and_an_approval_hold_work_during_the_wait(play: Run) -> None:
    got = await play(begins, ends_wrapped, nothing, cancel_at=3)
    assert (got.status, got.polls) == ("interrupted", 3)

    async def hold(db: Any, run_id: uuid.UUID, poll: int) -> None:
        if poll == 3:
            run = await db.get(m.AgentRun, run_id)
            run.context = {
                **run.context,
                "isolated_result": {"status": "waiting_for_approval", "output": "7500"},
            }
            await db.flush()

    got = await play(begins, ends_wrapped, nothing, on_poll=hold)
    assert (got.status, got.output, got.polls) == ("waiting_for_approval", "7500", 3)


def _asks_for_approval(at: int, **more: str) -> Callable[[Any, uuid.UUID, int], Any]:
    async def hold(db: Any, run_id: uuid.UUID, poll: int) -> None:
        if poll == at:
            run = await db.get(m.AgentRun, run_id)
            run.context = {
                **run.context,
                "isolated_result": {"status": "waiting_for_approval", "output": "7500", **more},
            }
            await db.flush()

    return hold


ENDS = lambda w: (w.says(3, FINAL), ends_wrapped(w))  # noqa: E731
PLAIN = lambda w: (w.writes(turn(text(FINAL))), w.acks())  # noqa: E731


@pytest.mark.parametrize(
    ("steps", "at"),
    [
        ([begins, ENDS], 2),
        ([begins, ends_wrapped], 7),
        ([begins, PLAIN, lambda w: w.writes(prompt(REMINDER)), ENDS], 4),
        ([begins, lambda w: (w.writes(api_error("API Error: 502")), w.acks())], 7),
        ([begins, lambda w: w.gone.set()], 2),
    ],
    ids=["same poll", "after the wait", "reminder turn", "failed call", "exit"],
)
async def test_an_approval_asked_for_in_the_last_poll_holds_the_run(
    play: Run, monkeypatch: pytest.MonkeyPatch, steps: list[Step], at: int
) -> None:
    """The model answers the refusal of its call at once: that is not the end of the run."""
    got = await play(*steps, on_poll=_asks_for_approval(at))
    assert (got.status, got.output, got.polls) == ("waiting_for_approval", "7500", at)


async def test_a_run_stopped_for_reaching_too_far_keeps_its_end(play: Run) -> None:
    """No decision wakes such a run, so its last word counts. While it works it is held."""
    too_far = _asks_for_approval(2, stopped_for="blast_radius")
    got = await play(begins, ENDS, on_poll=too_far)
    assert (got.status, got.output) == ("done", BOTH)
    got = await play(begins, nothing, ENDS, on_poll=too_far)
    assert (got.status, got.output, got.polls) == ("waiting_for_approval", "7500", 2)


@pytest.mark.parametrize("held", [True, False])
@pytest.mark.parametrize("breaks", ["logs", "wait"])
async def test_an_engine_that_fails_at_the_end_does_not_lose_a_held_call(
    play: Run, monkeypatch: pytest.MonkeyPatch, breaks: str, held: bool
) -> None:
    async def broken(self: Any, handle: Any, timeout_s: float = 0) -> Any:
        if handle.container_id != _AGENT_CONTAINER:
            return 0
        if breaks == "wait":
            await self.gone.wait()
        if held:
            holding.append(True)
        raise RuntimeError("the engine is gone")

    import runtime.runtime as rt

    holding: list[bool] = []
    asked = rt.NanoclawRuntime._held_for_approval

    async def lands_with_the_failure(self: Any, db: Any, **k: Any) -> Any:
        # After the last look of the loop.
        if holding and k.get("only_calls"):
            await _asks_for_approval(0)(db, k["run_id"], 0)
        return await asked(self, db, **k)

    monkeypatch.setattr(World, breaks, broken)
    monkeypatch.setattr(rt.NanoclawRuntime, "_held_for_approval", lands_with_the_failure)
    if held:
        got = await play(begins, lambda w: w.gone.set())
        assert (got.status, got.output) == ("waiting_for_approval", "7500")
    else:
        with pytest.raises(RuntimeError, match="the engine is gone"):
            await play(begins, lambda w: w.gone.set())


async def test_a_look_that_fails_too_does_not_hide_the_first_error(
    play: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The database went first, so the look for a held call goes the same way."""
    import runtime.runtime as rt

    asked = rt.NanoclawRuntime._held_for_approval
    broken: list[bool] = []

    async def gone(self: Any, handle: Any) -> Any:
        broken.append(True)
        raise RuntimeError("the first error")

    async def asks(self: Any, db: Any, **k: Any) -> Any:
        if broken and k.get("only_calls"):
            raise ValueError("the session is broken")
        return await asked(self, db, **k)

    monkeypatch.setattr(World, "logs", gone)
    monkeypatch.setattr(rt.NanoclawRuntime, "_held_for_approval", asks)
    with pytest.raises(RuntimeError, match="the first error"):
        await play(begins, lambda w: w.gone.set())


async def test_a_stopped_run_is_not_held(play: Run) -> None:
    got = await play(begins, ENDS, cancel_at=2, on_poll=_asks_for_approval(2))
    assert got.status == "interrupted"


async def test_what_an_earlier_container_still_does_is_not_this_legs(play: Run) -> None:
    """It is gone before the message is written that this leg waits for: it would take it."""
    seen: list[int] = []

    def leftover(w: World) -> None:
        w.writes(prompt("x"), turn(text("Alte Antwort.")))
        with sqlite3.connect(f"{w.session}/inbound.db") as conn:
            seen.append(conn.execute("SELECT count(*) FROM messages_in").fetchone()[0])

    got = await play(
        lambda w: (w.writes(prompt("x"), turn(text(WRAPPED))), w.says(1, FINAL), w.acks()),
        leftover=leftover,
    )
    assert seen == [0]
    assert (got.status, got.output) == ("done", FINAL)


async def test_a_silent_heartbeat_ends_the_wait_and_not_the_run(
    play: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nobody touches it while an acked answer is written: no reason to call it failed."""

    def stale(w: World) -> None:
        monkeypatch.setattr("runtime.runtime.heartbeat_age_s", lambda *a, **k: 1000.0)

    got = await play(begins, ends_wrapped, stale)
    assert (got.status, got.output) == ("done", f"{INTERIM}\n\n{FETCHED}")


async def test_the_runs_own_time_limit_ends_the_wait(play: Run) -> None:
    def out_of_time(w: World) -> None:
        w.now = 10.0**9

    got = await play(begins, ends_wrapped, out_of_time)
    assert (got.status, got.output) == ("done", f"{INTERIM}\n\n{FETCHED}")


async def test_what_an_earlier_leg_said_is_no_answer_of_this_one(play: Run) -> None:
    """A resumed run goes on in the same transcript, after a filler of the CLI's own."""
    got = await play(
        lambda w: (w.writes(FILLER, prompt("Freigegeben."), TOOL, TOOL_RESULT), w.acks()),
        nothing,
        before=lambda w: w.writes(prompt("x"), turn(text("Alte Antwort."))),
    )
    assert (got.status, got.output) == ("failed", "the harness produced no message")


@pytest.mark.parametrize("said", ["API Error: 502 upstream_error", "API Error: Request timed out."])
async def test_a_failed_model_call_is_waited_for_and_stays_a_failure(play: Run, said: str) -> None:
    """The harness delivers it unwrapped, without a reminder."""
    fails = lambda w: (w.writes(api_error(said)), w.acks())  # noqa: E731
    got = await play(begins, fails, nothing, lambda w: w.says(3, said))
    assert (got.status, got.output, got.polls) == ("failed", said, 4)

    got = await play(begins, fails)
    assert (got.status, got.output, got.polls) == ("failed", said, 7)


# ------------------------------------------------- how long is waited, and for whom


async def test_a_message_that_never_comes_is_waited_for_ten_seconds(play: Run) -> None:
    got = await play(begins, ends_wrapped)
    assert (got.output, got.polls) == (f"{INTERIM}\n\n{FETCHED}", 2 + 5)


async def test_a_reminder_that_never_comes_is_waited_for_two_minutes(play: Run) -> None:
    got = await play(begins, lambda w: (w.writes(turn(text(FINAL))), w.acks()))
    assert (got.output, got.polls) == (f"{INTERIM}\n\n{FETCHED}", 2 + 60)


async def test_a_later_turn_that_does_not_end_is_cut_and_the_log_says_so(
    play: Run, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="oc8.plugin.nanoclaw_runtime.runtime"):
        got = await play(
            begins,
            lambda w: (ends_wrapped(w), w.says(3, FINAL), w.writes(prompt("Und die neuen?"), TOOL)),
        )
    assert (got.status, got.output, got.polls) == ("done", BOTH, 2 + 60)
    assert len([r for r in caplog.records if "in the middle of a later turn" in r.message]) == 1


@pytest.mark.parametrize("late", range(1, 6))
async def test_plain_text_twice_whose_first_line_comes_after_the_ack(play: Run, late: int) -> None:
    got = await play(
        lambda w: (w.writes(prompt("Wie viele Leads?")), w.acks()),
        *[nothing] * (late - 1),
        lambda w: w.writes(turn(text(FINAL))),
        lambda w: w.writes(prompt(REMINDER)),
        lambda w: w.writes(turn(text(FINAL))),
    )
    assert (got.status, got.output) == ("done", FETCHED)
    assert got.left == []


@pytest.mark.parametrize("to", ["s.jsonl", "s/subagents/agent-1.jsonl"])
async def test_what_an_agent_of_the_agent_writes_is_no_answer(play: Run, to: str) -> None:
    def other(w: World) -> None:
        side = turn(text("Nebensache."))
        side["isSidechain"] = to == "s.jsonl"
        w.writes(side, to=to)
        projects = Path(w.session, "claude-home", "projects", "-workspace-agent")
        os.utime(projects / to, (4e9, 4e9))

    got = await play(
        lambda w: (w.writes(prompt("x"), turn(text(WRAPPED))), other(w), w.says(1, FINAL), w.acks())
    )
    assert (got.status, got.output, got.polls) == ("done", FINAL, 1)


# ------------------------------------------------------- which text is the answer

REPORT = "Voller Bericht: 17 Leads, davon 3 neu."


def reports(w: World) -> None:
    """The report by tool, and a word about it that nobody is sent."""
    w.says(1, REPORT)
    w.writes(prompt("x"), by_tool(REPORT), TOOL_RESULT, turn(text("Fertig.")))
    w.acks()


async def test_a_report_by_tool_is_kept_before_the_word_that_closes_the_turn(play: Run) -> None:
    got = await play(
        reports,
        lambda w: w.writes(prompt(REMINDER)),
        lambda w: w.writes(turn(text("Fertig, Bericht ist raus."))),
    )
    assert (got.status, got.output) == (
        "done",
        f"{REPORT}\n\n[von oc8 nachgereicht] Fertig, Bericht ist raus.",
    )

    got = await play(
        reports,
        lambda w: w.writes(prompt(REMINDER)),
        lambda w: (
            w.writes(turn(text('<message to="operator">Fertig.</message>'))),
            w.says(3, "Fertig."),
        ),
    )
    assert (got.status, got.output) == ("done", f"{REPORT}\n\nFertig.")


async def test_of_several_messages_by_tool_the_last_one_is_kept(play: Run) -> None:
    def closes(w: World) -> None:
        w.says(2, REPORT)
        w.writes(by_tool(REPORT), TOOL_RESULT, turn(text(WRAPPED)))
        w.says(3, FINAL)
        w.acks()

    got = await play(begins, closes)
    assert (got.status, got.output) == ("done", f"{REPORT}\n\n{FINAL}")


@pytest.mark.parametrize("closing", [REPORT, f'<message to="operator">\n{REPORT} </message>'])
async def test_a_report_that_is_said_twice_is_the_answer_once(play: Run, closing: str) -> None:
    got = await play(
        lambda w: (
            w.says(1, REPORT),
            w.writes(prompt("x"), by_tool(REPORT), TOOL_RESULT, turn(text(closing))),
            w.acks(),
        )
    )
    assert (got.status, got.output, got.polls) == ("done", REPORT, 1)


async def test_a_message_the_tool_refused_is_no_report(play: Run) -> None:
    got = await play(
        lambda w: (
            w.writes(prompt("x"), by_tool("An niemand."), TOOL_RESULT, turn(text(WRAPPED))),
            w.says(1, FINAL),
            w.acks(),
        )
    )
    assert (got.status, got.output) == ("done", FINAL)


async def test_a_card_is_a_report_as_well(play: Run) -> None:
    call = {"card": {"title": "Leads", "description": REPORT}}
    card = turn({"type": "tool_use", "name": "mcp__nanoclaw__send_card", "input": call})
    card["message"]["stop_reason"] = "tool_use"
    got = await play(
        lambda w: (
            w.says(1, REPORT),
            w.writes(prompt("x"), card, TOOL_RESULT, turn(text(WRAPPED))),
            w.says(3, FINAL),
            w.acks(),
        )
    )
    assert (got.status, got.output) == ("done", f"{REPORT}\n\n{FINAL}")


ERROR = "API Error: 502 upstream_error"


@pytest.mark.parametrize(
    "second",
    [
        lambda w: w.writes(turn(text("<internal>schon gesagt</internal>"))),
        lambda w: (w.writes(api_error(ERROR)), w.says(3, ERROR)),
        lambda w: w.writes(api_error(ERROR)),
        lambda w: w.writes(turn(THOUGHT)),
        lambda w: w.writes(FILLER),
    ],
    ids=["internal", "failed, delivered", "failed", "only a thought", "filler"],
)
async def test_a_second_turn_without_an_answer_leaves_the_first(play: Run, second: Step) -> None:
    got = await play(
        lambda w: (w.writes(prompt("x"), turn(text(FINAL))), w.acks()),
        lambda w: w.writes(prompt(REMINDER)),
        second,
    )
    assert (got.status, got.output) == ("done", FETCHED)


async def test_a_second_turn_that_fails_leaves_a_report_sent_by_tool(play: Run) -> None:
    got = await play(
        lambda w: (w.writes(prompt("x"), turn(text("Gleich."))), w.acks()),
        lambda w: (w.writes(prompt(REMINDER), by_tool(REPORT), TOOL_RESULT), w.says(1, REPORT)),
        lambda w: (w.writes(api_error(ERROR)), w.says(3, ERROR)),
    )
    assert (got.status, got.output) == ("done", REPORT)


@pytest.mark.parametrize(
    "end",
    [turn(text("<internal>ok</internal>")), api_error(ERROR), turn(THOUGHT)],
    ids=["internal", "failed", "only a thought"],
)
async def test_a_message_the_tool_refused_does_not_replace_the_answer(
    play: Run, end: dict[str, Any]
) -> None:
    got = await play(
        lambda w: (w.writes(prompt("x"), turn(text(FINAL))), w.acks()),
        lambda w: w.writes(prompt(REMINDER), by_tool("An den Chef."), REFUSED),
        lambda w: w.writes(end),
    )
    assert (got.status, got.output) == ("done", FETCHED)


async def test_of_two_messages_one_that_went_out_is_enough(play: Run) -> None:
    """The refused one does not bring back what the other has replaced."""
    got = await play(
        lambda w: (w.writes(prompt("x"), turn(text(FINAL))), w.acks()),
        lambda w: w.writes(prompt(REMINDER), by_tool("An den Chef.")),
        lambda w: (w.says(1, INTERIM), w.writes(by_tool(INTERIM, "b"), REFUSED)),
        lambda w: w.writes(turn(text("<internal>ok</internal>"))),
    )
    assert (got.status, got.output) == ("done", INTERIM)


async def test_a_long_leg_waits_as_long_for_the_turn_after_the_reminder(play: Run) -> None:
    """Its beginning is not read, so its first prompt is not seen."""
    result = {"type": "tool_result", "content": "x" * 900_000}
    long = [{"type": "user", "message": {"content": [result]}}] * 10
    got = await play(
        lambda w: (
            w.writes(prompt("x"), *long, turn(text("Entwurf.")), prompt(REMINDER)),
            w.acks(),
        ),
        *[nothing] * 9,
        lambda w: (w.writes(turn(text(WRAPPED))), w.says(1, FINAL)),
    )
    assert (got.status, got.output) == ("done", FINAL)


async def test_a_call_that_fails_on_the_operators_word_is_a_failure(play: Run) -> None:
    """The first answer does not answer it."""
    got = await play(
        begins,
        lambda w: (ends_wrapped(w), w.says(3, FINAL), w.writes(prompt("Und die neuen?"))),
        lambda w: (w.writes(api_error(ERROR)), w.says(5, ERROR)),
    )
    assert (got.status, got.output) == ("failed", ERROR)


async def test_the_clis_own_words_are_never_an_answer(play: Run) -> None:
    got = await play(lambda w: (w.writes(prompt("x"), FILLER), w.acks()))
    assert (got.status, got.output) == ("failed", "the harness produced no message")

    # Nor is the report of a failed call, after a later turn that said nothing.
    error = api_error("API Error: Request timed out.")
    lines = [prompt("x"), error, prompt("Und?"), turn(THOUGHT)]
    got = await play(lambda w: (w.writes(*lines), w.acks()))
    assert (got.status, got.output) == ("failed", "the harness produced no message")


async def test_internal_that_is_not_closed_is_asked_for_again(play: Run) -> None:
    """The harness counts it as text nobody was sent; oc8 shows nothing of it."""
    first = lambda w: (w.writes(turn(text("<internal>denke " + FINAL))), w.acks())  # noqa: E731
    got = await play(
        begins,
        first,
        lambda w: w.writes(prompt(REMINDER)),
        lambda w: (w.writes(turn(text(WRAPPED))), w.says(3, FINAL)),
    )
    assert (got.status, got.output) == ("done", BOTH)
    assert got.left == []

    got = await play(begins, first)
    assert (got.status, got.output) == ("done", INTERIM)


async def test_an_empty_envelope_brings_no_reminder(play: Run) -> None:
    said = f'<message to="operator"> </message>{FINAL}'
    got = await play(begins, lambda w: (w.writes(turn(text(said))), w.acks()))
    assert (got.status, got.output, got.polls) == ("done", f"{INTERIM}\n\n{FETCHED}", 2)


async def test_an_envelope_for_somebody_else_brings_one(play: Run) -> None:
    got = await play(
        begins,
        lambda w: (w.writes(turn(text('<message to="chef">17.</message>'))), w.acks()),
        lambda w: w.writes(prompt(REMINDER)),
        lambda w: (w.writes(turn(text(WRAPPED))), w.says(3, FINAL)),
    )
    assert (got.status, got.output) == ("done", BOTH)


# --------------------------------------------------- a file the container can write


@pytest.mark.parametrize("mark", ["\u2028", "\u2029", "\x85"])
async def test_a_line_ends_only_where_the_cli_ends_it(play: Run, mark: str) -> None:
    said = f"Es sind{mark}17 Leads."
    line = json.dumps(turn(text(f'<message to="operator">{said}</message>')), ensure_ascii=False)
    got = await play(
        lambda w: (w.writes(prompt("x"), line), w.acks()), nothing, lambda w: w.says(1, said)
    )
    assert (got.status, got.output, got.polls) == ("done", said, 3)


async def test_a_line_too_deep_to_be_read_does_not_cost_the_answer(play: Run) -> None:
    deep = '{"type": "assistant", "message": ' + "[" * 200_000
    got = await play(
        lambda w: (w.writes(prompt("x"), deep, turn(text(WRAPPED))), w.says(1, FINAL), w.acks())
    )
    assert (got.status, got.output) == ("done", FINAL)


async def test_the_transcripts_of_another_run_are_not_read(play: Run, tmp_path: Path) -> None:
    other = tmp_path / "sessions" / "other-agent" / "other-run" / "claude-home" / "projects" / "p"
    other.mkdir(parents=True)
    file = other / "s.jsonl"
    file.write_text(json.dumps(turn(text("GEHEIM"))) + "\n")
    os.utime(file, (4e9, 4e9))

    def links(w: World) -> None:
        os.symlink("../../..", f"{w.session}/claude-home/projects")
        w.says(1, INTERIM)
        w.acks()

    got = await play(links)
    assert (got.status, got.output) == ("done", INTERIM)


@pytest.mark.parametrize(
    "said",
    [
        '<message to="operator">' * 45_000,
        '<message to="' * 80_000,
        "<message" + " " * 1_000_000,
        ("<message" + " " * 1_000) * 1_000,
        '<message to="a"' + " " * 1_000_000,
        "<internal>" * 100_000,
        '<internal><message to="operator">' * 30_000,
    ],
    ids=range(7),
)
async def test_marks_without_an_end_cost_no_time(said: str) -> None:
    from runtime.transcript import reminds, sent_by_harness, visible

    started = time.process_time()
    visible(said), sent_by_harness(said), reminds(said)
    assert time.process_time() - started < 1.0
