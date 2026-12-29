"""The harness acks a turn first and writes its message second, and it acks as well when
it is about to ask for the same answer again. So `completed` is not the end of a run.

Nothing here depends on time: the run asks `cancel_check` once per poll, and each poll
plays the next step of the script before the adapter reads anything. The transcript lines
have the shape the pinned CLI writes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from oc8 import models as m
from tests.conftest import AppSessionFactory
from tests.plugins.nanoclaw.test_runtime import (
    _AGENT_CONTAINER,
    FakeDriver,
    _agent_and_run,
    _plugin_path,  # noqa: F401 -- the autouse fixture that makes `runtime` this capa's
    _say,
    _task_message_id,
)

pytestmark = pytest.mark.asyncio

INTERIM = "Ich schaue nach."
FINAL = "Es sind 17 Leads."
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

    def writes(self, *lines: dict[str, Any] | str) -> None:
        folder = Path(self.session) / "claude-home" / "projects" / "-workspace-agent"
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / "s.jsonl").open("a") as fh:
            for line in lines:
                fh.write((line if isinstance(line, str) else json.dumps(line)) + "\n")


def prompt(text: str) -> dict[str, Any]:
    return {"type": "user", "message": {"role": "user", "content": text}}


def turn(*parts: dict[str, Any], stop: str = "end_turn") -> dict[str, Any]:
    return {"type": "assistant", "message": {"content": list(parts), "stop_reason": stop}}


def text(said: str) -> dict[str, Any]:
    return {"type": "text", "text": said}


TOOL = turn({"type": "tool_use", "name": "mcp__nanoclaw__send_message"}, stop="tool_use")
TOOL_RESULT = {
    "type": "user",
    "message": {"content": [{"type": "tool_result", "content": "streng geheim"}]},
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
        waits: float = 60.0,
    ) -> Outcome:
        world = World(str(tmp_path))
        monkeypatch.setattr("runtime.runtime.get_sandbox_driver", lambda: world)
        monkeypatch.setattr("runtime.runtime.SESSION_ROOT_OVERRIDE", str(tmp_path))
        monkeypatch.setattr("runtime.runtime._POLL_SECONDS", 0.0)
        monkeypatch.setattr("runtime.runtime._DELIVERY_WAIT_S", waits, raising=False)
        monkeypatch.setattr("runtime.runtime._ANSWER_WAIT_S", waits, raising=False)
        left = list(steps)
        polls = 0

        tenant = uuid.uuid4()
        async with app_session(tenant) as db:
            agent, run_id = await _agent_and_run(db, tenant)

            async def poll() -> bool:
                nonlocal polls
                polls += 1
                assert polls < 500, "the run never ends"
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
                m.ActivityEvent.__table__.select().where(m.ActivityEvent.agent_id == agent.id)
            )
            feed = [row.message for row in rows]
        return Outcome(result.status, result.output, feed, polls, left)

    return _play


def begins(w: World) -> None:
    """A task, a note to the operator by tool, and the model still at work."""
    w.says(1, INTERIM)
    w.writes(prompt("Wie viele Leads?"), TOOL, TOOL_RESULT)


def ends_wrapped(w: World) -> None:
    w.writes(turn(text(WRAPPED)))
    w.acks()


def nothing(w: World) -> None:
    pass


async def test_a_poll_between_the_ack_and_its_message_waits_for_the_message(play: Run) -> None:
    got = await play(begins, ends_wrapped, lambda w: w.says(3, FINAL))
    assert (got.status, got.output) == ("done", FINAL)
    assert [x for x in got.feed if x in (INTERIM, FINAL)] == [INTERIM, FINAL]
    assert got.polls == 3, "and ends with it"


async def test_a_transcript_that_reaches_the_disk_after_the_ack_is_waited_for(play: Run) -> None:
    """The result is there before its line is written: one more look."""
    got = await play(
        begins,
        lambda w: w.acks(),
        lambda w: w.writes(turn(text(WRAPPED))),
        lambda w: w.says(3, FINAL),
    )
    assert (got.status, got.output) == ("done", FINAL)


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
    assert (got.status, got.output) == ("done", FINAL)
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
    assert (got.status, got.output) == ("done", FINAL)
    assert got.feed.count(FINAL) == 1
    assert got.left == []


async def test_an_answer_sent_by_tool_after_the_reminder_wins(play: Run) -> None:
    got = await play(
        begins,
        lambda w: (w.writes(turn(text("Fertig."))), w.acks()),
        lambda w: w.writes(prompt(REMINDER)),
        lambda w: (w.writes(TOOL, TOOL_RESULT), w.says(3, FINAL)),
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
    assert (got.status, got.output) == ("done", f"[von oc8 nachgereicht] {FINAL}")
    assert got.polls == 2


async def test_a_message_that_lands_after_the_wait_is_recorded_nowhere_twice(
    play: Run,
) -> None:
    def end(w: World) -> None:
        w.at_teardown = lambda: w.says(3, FINAL)
        ends_wrapped(w)

    got = await play(begins, end, waits=0.0)
    assert (got.status, got.output) == ("done", f"[von oc8 nachgereicht] {FINAL}")
    assert "<message" not in got.output
    assert [x for x in got.feed if FINAL in x] == []


@pytest.mark.parametrize("lines", [[], ["no json", '["a list"]', '{"type": "assistant"}']])
async def test_without_a_readable_transcript_the_ack_ends_the_run_as_before(
    play: Run, caplog: pytest.LogCaptureFixture, lines: list[str]
) -> None:
    with caplog.at_level(logging.WARNING, logger="oc8.plugin.nanoclaw_runtime.runtime"):
        got = await play(lambda w: (w.says(1, INTERIM), w.writes(*lines) if lines else 0, w.acks()))
    assert (got.status, got.output) == ("done", INTERIM)
    assert got.polls <= 2
    assert len([r for r in caplog.records if "transcript" in r.message]) == 1


@pytest.mark.parametrize(
    "last",
    [
        [turn(THOUGHT)],
        [turn(text("<internal>Der Kunde nervt.</internal>"))],
        [turn(text("<internal>nie geschlossen"))],
        [turn(text(f"<internal>{WRAPPED}</internal>"))],
        [],
    ],
    ids=[
        "only a thought",
        "only internal",
        "internal, not closed",
        "a message inside internal",
        "no line at all",
    ],
)
async def test_a_run_that_ends_without_a_word_waits_for_nothing(
    play: Run, last: list[dict[str, Any]]
) -> None:
    """What it sent by tool is its answer, at most one poll later than before."""
    got = await play(begins, lambda w: (w.writes(*last), w.acks()), waits=0.0)
    assert (got.status, got.output) == ("done", INTERIM)
    assert got.polls <= 3


async def test_a_run_that_did_and_said_nothing_still_fails(play: Run) -> None:
    """No thought and no tool result makes up for it."""
    got = await play(lambda w: (w.writes(prompt("x"), TOOL, TOOL_RESULT, turn(THOUGHT)), w.acks()))
    assert (got.status, got.output) == ("failed", "the harness produced no message")


async def test_a_delivered_answer_ends_the_run_in_the_same_poll(play: Run) -> None:
    got = await play(begins, lambda w: (w.says(3, FINAL), ends_wrapped(w)))
    assert (got.status, got.output, got.polls) == ("done", FINAL, 2)


async def test_an_exit_ends_the_wait_after_a_last_read(play: Run) -> None:
    got = await play(begins, ends_wrapped, lambda w: w.gone.set())
    assert (got.status, got.output) == ("done", f"[von oc8 nachgereicht] {FINAL}")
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
    assert (got.status, got.output) == ("done", FINAL)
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


async def test_a_silent_heartbeat_ends_the_wait_and_not_the_run(
    play: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nobody touches it while an acked answer is written: no reason to call it failed."""

    def stale(w: World) -> None:
        monkeypatch.setattr("runtime.runtime.heartbeat_age_s", lambda *a, **k: 1000.0)

    got = await play(begins, ends_wrapped, stale)
    assert (got.status, got.output) == ("done", f"[von oc8 nachgereicht] {FINAL}")


async def test_the_runs_own_time_limit_ends_the_wait(
    play: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    import runtime.runtime as rt

    real = rt.time.monotonic
    late = 0.0

    def out_of_time(w: World) -> None:
        nonlocal late
        late = 10.0**9

    class Clock:
        time = staticmethod(rt.time.time)

        @staticmethod
        def monotonic() -> float:
            return real() + late

    monkeypatch.setattr(rt, "time", Clock)
    got = await play(begins, ends_wrapped, out_of_time, waits=10.0**12)
    assert (got.status, got.output) == ("done", f"[von oc8 nachgereicht] {FINAL}")


async def test_what_an_earlier_leg_said_is_no_answer_of_this_one(play: Run) -> None:
    """A resumed run goes on in the same transcript, after a filler of the CLI's own."""
    filler = turn(text("No response requested."), stop="stop_sequence")
    filler["message"]["model"] = "<synthetic>"

    got = await play(
        lambda w: (w.writes(filler, prompt("Freigegeben."), TOOL, TOOL_RESULT), w.acks()),
        nothing,
        before=lambda w: w.writes(prompt("x"), turn(text("Alte Antwort."))),
    )
    assert (got.status, got.output) == ("failed", "the harness produced no message")


async def test_a_failed_model_call_is_waited_for_and_stays_a_failure(play: Run) -> None:
    """The harness delivers it unwrapped, without a reminder."""
    said = "API Error: 502 upstream_error"
    line = turn(text(said), stop="stop_sequence")
    line["isApiErrorMessage"] = True
    got = await play(
        begins, lambda w: (w.writes(line), w.acks()), nothing, lambda w: w.says(3, said)
    )
    assert (got.status, got.output, got.polls) == ("failed", said, 4)

    got = await play(begins, lambda w: (w.writes(line), w.acks()), waits=0.0)
    assert (got.status, got.output) == ("failed", said)
