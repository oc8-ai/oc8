"""C5 -- advisory reminders injected after a tool result (spec §6 C5).

Every function here is shared verbatim by the in-process engine and the
isolated runtime's /tool endpoint; they were moved out of engine.py without a
change of behaviour. The one-time cumulative budget note and the
consecutive-identical-call nudge never block or rewrite a call, only what the
model reads next.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

from oc8.agent.harness.calls import call_sig
from oc8.audit.tool_calls import kept_arguments
from oc8.modelrouter import ToolCall

#: Consecutive-identical-call counts that trigger a repeat-call reminder (see
#: track_repeat_tool_call). The first is a short nudge; the later two spell out
#: the tool, count and arguments -- by then a short nudge already failed once.
REPEAT_CALL_THRESHOLDS = (3, 5, 8)
_REPEAT_ARGS_PREVIEW_CHARS = 500


def track_repeat_tool_call(
    state: dict[str, Any], tc: ToolCall
) -> tuple[dict[str, Any], str | None]:
    """Advisory loop-hygiene guard: counts CONSECUTIVE calls to the same tool
    with canonically-identical arguments (via _call_sig, so this agrees with the
    approval-resume matcher on what "identical" means) and, once the count
    crosses a threshold, returns a reminder to inject -- never blocks or
    rewrites the call itself, only nudges the model to look at what it already
    has instead of repeating itself.

    Shared VERBATIM by the in-process engine (loop()'s own `_repeat_state`, a
    plain local dict) and the isolated runtime's /tool endpoint (persisted on
    run.context so it survives across that runtime's separate HTTP requests) --
    see "container parity is not automatic": duplicating this logic instead of
    sharing it is exactly how the two runtimes drift.

    `state` is `{"sig": str | None, "count": int}` (JSON-serializable on
    purpose, for the isolated runtime's context column) or `{}` for a fresh
    run. Returns the updated state and the reminder text, or None if no
    threshold was crossed this call.
    """
    # Both are kept with the run. That two refused notes look the same here costs nothing.
    tc = replace(tc, arguments=kept_arguments(tc.name, tc.arguments, core=True))
    sig = call_sig(tc)
    prior_count = state.get("count", 0) if state.get("sig") == sig else 0
    count = prior_count + 1
    new_state = {"sig": sig, "count": count}
    if count not in REPEAT_CALL_THRESHOLDS:
        return new_state, None
    if count == REPEAT_CALL_THRESHOLDS[0]:
        return new_state, (
            "You are repeating the exact same tool call with identical "
            "arguments. Carefully analyze the previous result before calling "
            "again -- if it already answered your question, act on it instead "
            "of repeating the call."
        )
    args_preview = json.dumps(tc.arguments, sort_keys=True, default=str)
    if len(args_preview) > _REPEAT_ARGS_PREVIEW_CHARS:
        args_preview = args_preview[: _REPEAT_ARGS_PREVIEW_CHARS - 1] + "…"
    return new_state, (
        f"You have now called '{tc.name}' {count} times in a row with the "
        f"exact same arguments ({args_preview}). This strongly suggests you "
        "are stuck in a loop. Stop and reconsider: either the result you "
        "already have answers this, or the call cannot succeed and you should "
        "try a different approach or explain the blocker instead of repeating it."
    )


#: Consecutive STEPS that call one reading tool with DIFFERENT arguments
#: before an advisory nudge (spec §11.5): fetching page after page, or
#: searching with one rewording after another, is a loop the identical-call
#: guard above never sees. Only reading tools: a bulk write (one update per
#: record) is the work itself, never a loop to talk the model out of.
SAME_TOOL_STREAK = 4


def track_same_tool_streak(
    state: dict[str, Any], tc: ToolCall, *, step_no: int, tier: str | None
) -> tuple[dict[str, Any], str | None]:
    """Advisory like track_repeat_tool_call, shared the same way by both
    runtimes. Counts consecutive steps that call the same `read`-tier tool
    (`tier` is the call's risk tier, as the gate classified it) -- several
    parallel calls in one step count once -- and, at the SAME_TOOL_STREAK-th
    step, returns a nudge, unless the arguments never changed, which is the
    identical-call guard's to say. Any other tier leaves the state alone.

    `state` is `{"tool": str, "count": int, "step": int, "sigs": list[str]}`
    or `{}`."""
    if tier != "read":
        return state, None
    sig = call_sig(tc)
    sigs = [*list(state.get("sigs") or [])[-(SAME_TOOL_STREAK * 2) :], sig]
    if state.get("tool") != tc.name:
        return {"tool": tc.name, "count": 1, "step": step_no, "sigs": [sig]}, None
    if state.get("step") == step_no:
        return {**state, "sigs": sigs}, None
    count = int(state.get("count", 0)) + 1
    new_state = {"tool": tc.name, "count": count, "step": step_no, "sigs": sigs}
    if count != SAME_TOOL_STREAK or len(set(sigs)) == 1:
        return new_state, None
    return new_state, (
        f"You have called '{tc.name}' in {count} steps in a row with different "
        "arguments. If these are rewordings of one lookup, answer from what "
        "you have and say what you could not find; if each call is a "
        "separate item of the task, carry on."
    )


#: Warned once per run when tool results have cumulatively used a large slice
#: of a typical context window, well before the model actually runs out of
#: room. Hitting the wall produces no error at all, just a silently empty
#: answer, so the model needs the nudge while it can still act on it.
TOOL_OUTPUT_BUDGET_WARNING_CHARS = 150_000


def tool_output_budget_reminder(total_chars: int) -> str:
    """Reminder injected the first time this run's cumulative tool-result size
    crosses TOOL_OUTPUT_BUDGET_WARNING_CHARS. Shared verbatim by the in-process
    engine and the isolated runtime's /tool endpoint, same reasoning as
    todo_continuation_reminder above."""
    return (
        f"[System note: tool results in this run have grown to roughly {total_chars:,} "
        "characters so far. The files are kept; query narrower or process them with "
        "run_program instead of paging further -- an oversized transcript can silently "
        "exhaust your own response budget later in this run, with no error message.]"
    )


#: Steps left in a run's budget when the model hears it should answer next.
STEPS_LEFT_WARNING = 3


def steps_left_reminder(steps_left: int, *, answer_next: bool) -> str:
    """Said once per run when a step budget is nearly spent (spec §11.2).
    `answer_next` for a chat turn someone waits for; any other run is told
    neutrally to finish or summarise."""
    unit = "step" if steps_left == 1 else "steps"
    if answer_next:
        return (
            f"{steps_left} {unit} left -- answer next. Use what you already have; "
            "say plainly what you could not find."
        )
    return (
        f"{steps_left} {unit} left in this run's budget -- finish, or summarise "
        "what is done and what is still open."
    )
