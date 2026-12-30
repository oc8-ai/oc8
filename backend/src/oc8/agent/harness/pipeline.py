"""The harness pipeline (spec §3.2).

Package 1 carries the two stateful phases both runtimes share today: C
(`shape`, the C5 reminders) and D (`may_finish`, the D1 todo continuation).
The B-stages live as plain functions in `stages/` for now because the two
runtimes call them at two different points of their loops (authorisation
before the hooks and the approval branch, the record guards right before
dispatch); folding them into one `gate()` would reorder hook execution, which
package 1 must not do. Package 5 introduces `gate()` when B1-B5 land.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from oc8.agent.bulk_calls import call_effects
from oc8.agent.harness.caps import ModelCaps
from oc8.agent.harness.procedures import (
    PROCEDURE_CONTINUATION_MAX_ROUNDS,
    open_required_procedures,
    procedure_continuation_reminder,
    procedure_denial,
    procedure_exhausted_note,
)
from oc8.agent.harness.prompts import format_step_stamp, resolve_timezone
from oc8.agent.harness.stages.b_approval import render_preview
from oc8.agent.harness.stages.b_read_before_write import read_before_write_denial
from oc8.agent.harness.stages.b_risk_tier import CONTROL_TOOL_TIERS
from oc8.agent.harness.stages.b_web_access import web_access_scope, web_access_verdict
from oc8.agent.harness.stages.c_errors import ToolError, render_error
from oc8.agent.harness.stages.c_provenance import fence_external
from oc8.agent.harness.stages.c_reminders import (
    STEPS_LEFT_WARNING,
    TOOL_OUTPUT_BUDGET_WARNING_CHARS,
    steps_left_reminder,
    tool_output_budget_reminder,
    track_repeat_tool_call,
    track_same_tool_streak,
)
from oc8.agent.harness.stages.c_spill import Spill, maybe_spill
from oc8.agent.harness.stages.d_result import RESULT_NUDGE_MAX_ROUNDS, RESULT_REMINDER
from oc8.agent.harness.stages.d_todo import (
    TODO_CONTINUATION_MAX_ROUNDS,
    todo_continuation_exhausted_note,
    todo_continuation_reminder,
)
from oc8.agent.harness.stages.d_verify import (
    VERIFY_MAX_ROUNDS,
    verify_exhausted_note,
    verify_reminder,
)
from oc8.agent.harness.state import HarnessState, Ledger
from oc8.agent.provenance import shorten_long_strings
from oc8.guardrails.model import BasicSetting
from oc8.guardrails.runtime import basic_posture
from oc8.modelrouter import ToolCall
from oc8.skills.schema import Step


@dataclass
class ShapedResult:
    #: What goes into the tool message.
    output: str
    #: User-role messages to append after the tool message, in this order.
    reminders: list[str] = field(default_factory=list)
    #: Full tool result to persist when the output is represented by a preview.
    spill: Spill | None = None


@dataclass(frozen=True)
class FinishVerdict:
    ok: bool
    #: When not ok: the continuation nudge to append as a user message.
    reminder: str | None = None
    #: When ok but todos are still open: appended to the run's output so a run
    #: that gave up does not look like one that finished. The chat answer
    #: drops it again (harness/internal_notes.py).
    exhausted_note: str | None = None


@dataclass(frozen=True)
class GateVerdict:
    effect: Literal["allow", "ask", "deny"]
    reason: str = ""
    rule: str = ""
    preview: str = ""
    justification: str = ""
    tier: str = "write"
    #: What a web-access ask is about (`b_web_access`): the host, or
    #: `web_search`. Stored on the approval as `payload["scope"]`.
    scope: str | None = None


class Harness:
    def __init__(self, *, state: HarnessState | None = None, caps: ModelCaps | None = None) -> None:
        self.state = state if state is not None else HarnessState()
        self.caps = caps if caps is not None else ModelCaps()
        #: Web calls let through while only the person's own words were in the turn, by id.
        self._web_before_messenger: set[str] = set()

    @classmethod
    def from_run_context(cls, ctx: dict[str, Any], *, caps: ModelCaps | None = None) -> Harness:
        """The isolated runtime's constructor: state travels on `run.context`
        between its /step and /tool requests."""
        return cls(state=HarnessState.from_run_context(ctx), caps=caps)

    def store(self, ctx: dict[str, Any]) -> None:
        self.state.store(ctx)

    # ----------------------------------------------------------------- phase B

    def gate(
        self,
        tc: ToolCall,
        *,
        tier: str,
        ledger: Ledger,
        connection: str,
        config: dict[str, Any] | None,
        basic: BasicSetting,
        rules_decided: bool,
        record_label: str,
        identity: tuple[str, str] | None,
        procedures: Sequence[tuple[str, str, tuple[Step, ...]]] | None = None,
        always_ask_writes: bool = False,
        web_consent: frozenset[str] = frozenset(),
        web_core: bool = True,
        web_refusal: str | None = None,
        identities: Sequence[tuple[str, str]] = (),
    ) -> GateVerdict:
        """`web_consent`: web scopes the person approved themselves on this
        turn (`control_tools.person_web_consent`), on top of the run's
        recorded ones. `web_core`: the call is the core tool of its name
        (`is_core_call`) -- only the core `fetch_url` / `web_search` reach
        the web through oc8, so a connection's own tool of the same name is
        never asked about here. `web_refusal`: the tool's own refusal of this
        call (`control_tools.web_call_refusal`), denied with before anybody
        is asked -- a card for a call that would only be refused leads
        nowhere.

        `rules_decided`: the agent's rules already decided this call
        (`oc8.guardrails.runtime.decide_connection_call`, the basic setting
        included), so the posture step is skipped; a call no rule decides
        (a control tool) gets `basic_posture` of the agent's `basic`
        setting."""
        if procedures is not None:
            hit = procedure_denial(
                tool=tc.name,
                tier=tier,
                skills=procedures,
                ledger=ledger,
                procedure=self.state.procedure,
            )
            if hit is not None:
                reason, _slug = hit
                return GateVerdict(
                    effect="deny",
                    reason=reason,
                    rule="procedure",
                    tier=tier,
                )

        denial = read_before_write_denial(
            tool=tc.name,
            tier=tier,
            identity=identity,
            ledger=ledger,
            connection=connection,
            config=config,
            label=record_label,
            identities=identities,
        )
        if denial is not None:
            suffix = (
                "This is a policy decision, not a tool error — "
                "do not retry the same change another way."
            )
            if suffix not in denial:
                denial = f"{denial.rstrip()} {suffix}"
            return GateVerdict(
                effect="deny",
                reason=denial,
                rule="read_before_write",
                tier=tier,
            )

        # Web access asks per host, for every agent whatever its autonomy.
        web = (
            web_access_verdict(
                tc.name,
                tc.arguments,
                approved=frozenset(self.state.web_scopes) | web_consent,
                refusal=web_refusal,
            )
            if web_core
            else None
        )
        if web is not None:
            return web
        if (
            web_core
            and not self.state.words_by_messenger
            and web_access_scope(tc.name, tc.arguments)
        ):
            self._web_before_messenger.add(tc.id)

        if (
            not rules_decided
            and basic_posture(basic, tier, always_ask_writes=always_ask_writes) == "ask"
        ):
            return GateVerdict(
                effect="ask",
                preview=self.preview(
                    tc, connection=connection, config=config, record_label=record_label
                ),
                tier=tier,
            )

        return GateVerdict(effect="allow", tier=tier)

    @staticmethod
    def preview(
        tc: ToolCall, *, connection: str, config: dict[str, Any] | None, record_label: str
    ) -> str:
        """The human-readable question an approval card asks about `tc`:
        the connection's `approval_templates` entry for the tool, else a
        neutral one. Also for a call the rules held before the gate ran. A
        call that does more than its name says (`agent.bulk_calls`) adds what:
        how many records, their value, linked records it deletes."""
        cfg = config or {}
        templates = cfg.get("approval_templates")
        template = templates.get(tc.name) if isinstance(templates, dict) else None
        question = render_preview(
            tool=tc.name,
            connection=connection,
            arguments=tc.arguments,
            template=str(template) if template is not None else None,
            record=record_label,
        )
        effects = call_effects(cfg, tc.name, tc.arguments).sentence()
        return f"{question} {effects}" if effects else question

    def note_web_access(self, tc: ToolCall, *, core: bool) -> bool:
        """Record the web scope a call reached once it ran, so later calls to
        the same host (or later searches) this run pass the gate. True when
        the scope is new (the in-process engine then persists the set).
        `core`: the call was the core tool of its name (`is_core_call`); a
        connection's own `fetch_url` reached nothing the gate approved.

        Not for a call let through before words from a messenger came in: it
        may finish, but what let it through does not hold for those. One a
        card approved never passed the gate in this leg, and counts."""
        before = tc.id in self._web_before_messenger
        self._web_before_messenger.discard(tc.id)
        if not core or (before and self.state.words_by_messenger):
            return False
        scope = web_access_scope(tc.name, tc.arguments)
        if scope is None or scope in self.state.web_scopes:
            return False
        self.state.web_scopes.add(scope)
        return True

    # ----------------------------------------------------------------- phase C

    def shape(
        self,
        tc: ToolCall,
        output: str,
        *,
        max_steps: int,
        tz: str = "UTC",
        source: str = "oc8",
        error: ToolError | None = None,
        tier: str | None = None,
        answer_next: bool = False,
    ) -> ShapedResult:
        """C2 + C6 + C1 + C3 + C5: shape failures, fence successful external
        results, spill large results, stamp, count against the per-run budget,
        and track consecutive identical calls. Reminder order remains repeat
        nudge, then budget note.

        `tier` is the call's risk tier as the gate classified it (None: a
        core tool's own static tier, else not counted); only a `read` call
        counts toward the same-tool streak. `answer_next` words the
        steps-left note for a chat turn someone waits for
        (`wrap_up.wrap_up_applies`).
        """
        if error is not None:
            output = render_error(tc.name, source, error)
        elif source != "oc8":
            output = fence_external(shorten_long_strings(output), source=f"{source}:{tc.name}")
        tz_label, resolved_tz = resolve_timezone(tz)
        now = dt.datetime.now(resolved_tz)
        stamp = format_step_stamp(
            step_no=self.state.step_no, max_steps=max_steps, now=now, tz_label=tz_label
        )
        preview, spill = maybe_spill(tc.name, output, step_no=self.state.step_no)
        stamped = f"{stamp} {preview}"
        self.state.tool_output_chars += len(stamped)
        budget_note: str | None = None
        if (
            not self.state.tool_output_budget_warned
            and self.state.tool_output_chars >= TOOL_OUTPUT_BUDGET_WARNING_CHARS
        ):
            self.state.tool_output_budget_warned = True
            budget_note = tool_output_budget_reminder(self.state.tool_output_chars)
        self.state.repeat, repeat_reminder = track_repeat_tool_call(self.state.repeat, tc)
        self.state.tool_streak, streak_reminder = track_same_tool_streak(
            self.state.tool_streak,
            tc,
            step_no=self.state.step_no,
            tier=tier if tier is not None else CONTROL_TOOL_TIERS.get(tc.name),
        )
        steps_left = max_steps - self.state.step_no
        steps_note: str | None = None
        if 1 <= steps_left <= STEPS_LEFT_WARNING and not self.state.steps_left_warned:
            self.state.steps_left_warned = True
            steps_note = steps_left_reminder(steps_left, answer_next=answer_next)
        reminders = [
            r for r in (repeat_reminder, streak_reminder, budget_note, steps_note) if r is not None
        ]
        return ShapedResult(output=stamped, reminders=reminders, spill=spill)

    # ----------------------------------------------------------------- phase D

    def may_finish(
        self,
        open_todos: list[dict[str, str]],
        *,
        can_continue: bool = True,
        procedures: Sequence[tuple[str, str, tuple[Step, ...]]] | None = None,
        result_missing: bool = False,
    ) -> FinishVerdict:
        """Run D1 todo continuation, then D2 procedure, then D3 verification.

        `can_continue` is the caller's own step budget (the isolated runtime
        checks it explicitly; the in-process loop bound handles it).
        """
        if open_todos and can_continue and self.state.todo_rounds < TODO_CONTINUATION_MAX_ROUNDS:
            self.state.todo_rounds += 1
            return FinishVerdict(
                ok=False,
                reminder=todo_continuation_reminder(open_todos, self.state.todo_rounds),
            )
        d1_note = todo_continuation_exhausted_note(open_todos) if open_todos else None

        open_proc: list[tuple[str, str, str]] = []
        if procedures:
            open_proc = open_required_procedures(
                procedures,
                ledger=self.state.ledger,
                procedure=self.state.procedure,
            )
        if (
            open_proc
            and can_continue
            and self.state.procedure_rounds < PROCEDURE_CONTINUATION_MAX_ROUNDS
        ):
            self.state.procedure_rounds += 1
            return FinishVerdict(
                ok=False,
                reminder=procedure_continuation_reminder(open_proc, self.state.procedure_rounds),
            )
        d2_note = procedure_exhausted_note(open_proc) if open_proc else None

        pending = [
            self.state.ledger.entities[key]
            for key in self.state.ledger.writes_unverified
            if key in self.state.ledger.entities
        ]
        self.state.ledger.writes_unverified = [
            key for key in self.state.ledger.writes_unverified if key in self.state.ledger.entities
        ]
        d3_note = None
        if pending and can_continue and self.state.verify_rounds < VERIFY_MAX_ROUNDS:
            self.state.verify_rounds += 1
            return FinishVerdict(ok=False, reminder=verify_reminder(pending))
        if pending:
            d3_note = verify_exhausted_note(pending)
        if result_missing and can_continue and self.state.result_rounds < RESULT_NUDGE_MAX_ROUNDS:
            self.state.result_rounds += 1
            return FinishVerdict(ok=False, reminder=RESULT_REMINDER)
        notes = [note for note in (d1_note, d2_note, d3_note) if note]
        return FinishVerdict(ok=True, exhausted_note="\n\n".join(notes) or None)
