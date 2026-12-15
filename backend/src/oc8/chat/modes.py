"""Slash commands as MODE SWITCHES, not prompt macros (§5.2 of the AI
workplace design).

The distinction is the whole point. A prompt macro expands into text and hopes
the model complies; a mode changes what the run may DO. `/ask` does not ask the
model nicely to avoid tools -- it has none. `/plan` does not request restraint
-- every non-read call is denied by the PEP, audited as a denial, and comes
back to the model as a readable refusal naming `/do` as the way forward.

Three rules this module exists to keep:

1. **A mode can only ever remove authority.** There is no field here that
   grants anything and no branch that returns "allowed". `mode_refusal`
   returns a refusal or None, and None means "this module has no opinion" --
   the department frame and the agent's narrowing still decide, unchanged.
2. **One parser.** The web composer, the Telegram door and any future channel
   all send ordinary message text; the command is recognised HERE, so the two
   surfaces cannot disagree about what `/plan` means or which commands exist.
3. **An unknown command is a message.** Somebody typing "/etc/passwd is world
   readable?" gets their question asked, not a mode switch and not an error.

`/handoff` and `/review` from the design's table are deliberately not here:
one converts a room outcome and the other needs a second participant. `/budget`
is not here either -- the frontend already holds that number (GET
/budgets/status) and modelling it as an agent turn would spend a run to print
a figure.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from oc8.authz.pdp import required_right


@dataclass(frozen=True)
class ChatMode:
    """One mode a chat turn can be in.

    `allows_tools=False` means no tool at all -- the cheap path. `allows_writes`
    is only consulted when tools are allowed at all.
    """

    key: str
    #: One line, English, shown in the composer's picker. The frontend maps a
    #: known key to a translated string and falls back to this text for a key
    #: it does not know, so a mode added later is still readable without a
    #: frontend release.
    summary: str
    #: Appended to the run's task text. English, like every other backend
    #: string; the model is not a UI.
    instruction: str
    allows_tools: bool = True
    allows_writes: bool = True
    #: Stays on the chat (`ChatSession.mode`) after the turn that set it, and
    #: every later turn without a command of its own runs in it until the member
    #: leaves it. Every other mode applies to one turn.
    sticky: bool = False
    #: Core tools this read-only mode does NOT withhold although they are in
    #: `WRITING_CONTROL_TOOLS`. An exemption from the removal, never a grant:
    #: the frame, the narrowing and the tool's own dispatch still decide.
    permitted_writes: frozenset[str] = frozenset()
    #: Only the tenant's Assistant (the Copilot) offers this mode: its tools
    #: exist on no other agent. Anywhere else the command is refused where the
    #: sender can be told (`ModeNotAvailable`) and is plain text otherwise.
    assistant_only: bool = False


class ModeNotAvailable(ValueError):
    """A mode this chat does not offer (Agent mode outside the Copilot chat)."""


#: The refusal's sentence: shown as-is by the composer, like every mode refusal.
ASSISTANT_ONLY_REFUSAL = "agent mode is only available in the Copilot chat"


ASK = ChatMode(
    key="ask",
    summary="Answer from what you already know. No tools, no systems touched.",
    instruction=(
        "Answer this question directly from the conversation and your own knowledge. "
        "No tool is available to you for this turn -- if you cannot answer without "
        "one, say exactly what you would need to look up and stop there."
    ),
    allows_tools=False,
    allows_writes=False,
)

PLAN = ChatMode(
    key="plan",
    summary="Work out the steps and show them. Changes nothing.",
    instruction=(
        "Produce a plan: the steps you would take, in order, with what each one "
        "needs and what could go wrong. You may look things up, but every tool "
        "that would change anything is withheld for this turn -- do not attempt "
        "one, and do not hand the work to another agent. End with the single "
        "question a human has to answer before this can proceed."
    ),
    allows_tools=True,
    allows_writes=False,
)

DO = ChatMode(
    key="do",
    summary="Carry out what was agreed, under the usual guardrails.",
    instruction=(
        "Carry out what has been agreed in this conversation. Your department's "
        "guardrails and approval thresholds apply exactly as they always do: if "
        "something needs a human, ask for it rather than working around it."
    ),
)

SUMMARISE = ChatMode(
    key="summarise",
    summary="Condense this conversation into a decision record.",
    instruction=(
        "Condense this conversation into a decision record: what was decided, by "
        "whom, what is still open, and what happens next. Use only what is in the "
        "conversation above -- no tool is available for this turn, so do not go "
        "and check anything, and do not invent a decision nobody made."
    ),
    allows_tools=False,
    allows_writes=False,
)

AGENT = ChatMode(
    key="agent",
    summary="Set up a new agent together, step by step. Changes nothing until you confirm.",
    instruction=(
        "You are setting up one new agent with the person -- or, when the need "
        "takes more (several agents, changes to existing ones, a flow), a whole "
        "solution: then follow your Solutions instructions with solution_options, "
        "check_flow and propose_solution instead of the one-agent card. builder_options "
        "lists the departments, connected systems, models and skills they may "
        "use, with their ids, and the mission guide. Call it once before you "
        "write the mission (entering Agent mode returns only a short version "
        "without the guide); call it again only when a list you need ends with "
        "+N more (pass query, part of a name) or you need every tool of a "
        "system (section tools). Ask only what you cannot infer, with "
        "ask_user and structured questions (at most 6 per round, at most 3 "
        "rounds in total): the department (pre-select their own), when the agent "
        "works (on demand, a schedule, an event), which connected systems, and "
        "what it must never do without approval. Ask about the job itself too, "
        "where you cannot infer it: what result the agent delivers and who reads "
        "it, what counts as noteworthy (thresholds, priorities), and what it does "
        "when it finds nothing. Once the need is clear, and before you propose "
        "anything, call find_templates once with the agent's job: it looks for "
        "an existing agent or capa template that already does it. If it returns "
        "candidates, the person sees them as a card: tell them so in one "
        "sentence and wait for their choice there; build from scratch only when "
        "they decline. If it finds none, continue without mentioning templates. "
        "Prefer an existing department "
        "that fits; propose a new one (newDepartment with a name and goal, "
        "instead of departmentId) only when builder_options allows it and the "
        "agent clearly belongs to a different area than every existing "
        "department -- e.g. only General exists and the agent is clearly sales. "
        "If builder_options does not allow it, pick the best-fitting existing "
        "department and say why. Propose everything else "
        "yourself: name, role title, model, skills and the mission. The mission "
        "is the agent's full working instructions, the only part of its prompt "
        "that describes this job: write it by the mission guide builder_options "
        "gives (its sections, 150-400 words), never as a one-paragraph summary. "
        "For a schedule or an event always pass taskText: the concrete "
        "instruction for one run (period, scope, what to deliver), not a copy of "
        "the mission. Then call "
        "propose_agent once with the complete agent as plain fields "
        "(departmentId, name, roleTitle, mission, modelId, skillIds, schedule, "
        "taskText, systems, limits -- ids from builder_options); the person sees it as a "
        "card and nothing is created until they confirm there. If they ask for "
        "changes, call propose_agent again with the revised agent -- it replaces "
        "the previous one. If no connected system fits, say so plainly and use "
        "the reason builder_options gives: tools and integrations are installed "
        "on the Capas page (/capas) and connected on the Connections page "
        "(/connections), with an organisation login or the person's own sign-in; "
        "the Knowledge page (/knowledge) is only for data sources. Do not propose "
        "an agent that cannot work. A turn starting with 'oc8 notice:' means "
        "the person clicked Create and oc8 refused it; it names the failed step, "
        "why and a code. Explain it in one or two plain sentences, then either "
        "call propose_agent once with the corrected agent (drop or replace the "
        "failing part, fix the schedule, pick another department or name) and "
        "say what you changed, or, if only the person can fix it, say exactly "
        "what to do and on which page. Never propose the same agent unchanged. "
        "Dashboards: when the person wants to keep an eye on figures over time, "
        "give the agent a dashboard it fills -- first call builder_options with "
        "section dashboards for the spec catalogue, then for a new agent add "
        "board (title and spec) to propose_agent; for an existing agent, or to "
        "change a dashboard that section lists, call propose_board. "
        "Every other tool that would change anything is withheld."
    ),
    allows_tools=True,
    allows_writes=False,
    sticky=True,
    permitted_writes=frozenset({"ask_user", "propose_agent", "propose_board", "propose_solution"}),
    assistant_only=True,
)

#: Keyed by command word. Insertion order is picker order.
MODES: dict[str, ChatMode] = {m.key: m for m in (ASK, PLAN, DO, SUMMARISE, AGENT)}

ACT = ChatMode(
    key="act",
    summary="The Copilot acts through a connection you allowed in this chat.",
    instruction=(
        "The person allowed you to act directly through the connections whose "
        "tools you now have, in this conversation only. Use only those. If an "
        "agent in the roster fits the request, delegate to it instead. Reading "
        "needs no further approval; every change asks the person again, so call "
        "the tool and let them decide -- never ask them to confirm in words "
        "first. Link every record you mention with the link its tool result "
        "gave you, and never invent a link."
    ),
    assistant_only=True,
)

#: Modes oc8 sets from state, never from a command: not parsed, not in the
#: picker. ACT is on while the chat holds a direct-access grant (§6).
AUTOMATIC_MODES: dict[str, ChatMode] = {ACT.key: ACT}

#: Core-owned tools that CHANGE something, and therefore have no business in a
#: read-only mode. The connection tools are classified by the pack's own
#: `scopes` and resolved through `required_right`; these are not on any
#: connection, so they are named here.
#:
#: `delegate_task` is in the list and that is the point: "executes nothing"
#: has to include "does not get somebody else to execute it". So are
#: `run_shell`/`run_program`: executing a command is the opposite of "changes
#: nothing". `render_component`, `todo_write`, `search_*`, `fetch_url`,
#: `view_images` and the read_* family are absent -- they show, list or read
#: and change nothing outside the run.
#:
#: `enter_agent_mode` is in the list too, although it touches no system: it
#: switches the chat into Agent mode, which may propose an agent. A mode may
#: only narrow, so a read-only turn (/plan) never enters another mode that
#: could do more than it (Ruling A22).
#:
#: Every OTHER core tool counts as a read in a read-only mode (see
#: `mode_refusal`): core tools carry no connection scopes, so `required_right`
#: would otherwise fail them closed to "modify" and /plan could not look
#: anything up.
WRITING_CONTROL_TOOLS: frozenset[str] = frozenset(
    {
        "memory_write",
        "delegate_task",
        "write_output_file",
        "propose_change",
        "propose_agent",
        "propose_board",
        "propose_solution",
        "enter_agent_mode",
        "decide_approval",
        "request_decision",
        "notify_owner",
        "ask_user",
        "run_shell",
        "run_program",
        "responsibility_open",
        "responsibility_update",
        "responsibility_close",
        "schedule_followup",
        "cancel_followup",
        # Raises an approval: a read-only turn asks nobody for anything.
        "offer_direct_access",
        # Writes dashboard data: a read-only turn records nothing.
        "board_write",
    }
)

#: `Decision.reason_code` of a refusal that came from the turn's mode rather than
#: from the frame. The control-tool dispatcher stops on it for EVERY core tool,
#: reads included: under /ask a read is withheld too, and a reading control
#: tool has no reason of its own to look at its decision.
MODE_WITHHELD = "mode_withheld"

#: A leading command word, lowercase, followed by whitespace and a body.
#:
#: The `\s+` is what keeps "/etc/passwd is world readable?" a question: after
#: "etc" comes a slash, not whitespace, so the whole pattern fails and the text
#: is returned untouched. DOTALL so a multi-line body is one group.
_LEADING = re.compile(r"^/([a-z][a-z0-9-]*)\s+(.*)$", re.DOTALL)


def parse_command(text: str) -> tuple[ChatMode | None, str]:
    """`(mode, message)` -- the mode this turn is in and the text to actually send.

    Returns `(None, text)` unchanged for anything that is not a known command
    with a body: an unknown command, a path, an uppercase word, a command that
    is not at the very start, and a bare `/ask` with nothing after it. That
    last one matters: there is nothing to ask yet, so it is a literal message,
    and this is how "a message that legitimately begins with `/` must still be
    sendable" stays true even for the degenerate case.
    """
    match = _LEADING.match(text)
    if match is None:
        return None, text
    mode = MODES.get(match.group(1))
    if mode is None:
        return None, text
    body = match.group(2).strip()
    if not body:
        return None, text
    return mode, body


#: Run-context key `enter_agent_mode` sets: the mode a run switched its chat
#: into, written to the chat at the leg's end (`chat.service.apply_entered_mode`).
ENTERED_MODE: Final = "entered_mode"


def mode_from_context(context: Mapping[str, Any] | None) -> ChatMode | None:
    """The mode a run was enqueued in, read back off `AgentRun.context`.

    An unknown key resolves to None -- fail OPEN, deliberately: a run enqueued
    by a newer release whose mode this process does not know must still execute
    with its ordinary authority rather than have every tool denied by a rule
    nobody can read.
    """
    if not context:
        return None
    key = str(context.get("chat_mode") or "")
    return MODES.get(key) or AUTOMATIC_MODES.get(key)


def mode_directive(mode: ChatMode) -> str:
    """The line appended to the run's task text, so the model is told the same
    thing the PEP is about to enforce. Belt and braces, in that order: the
    enforcement is `mode_refusal`, this is only the courtesy of saying so."""
    return f"[Mode: {mode.key}] {mode.instruction}"


def mode_refusal(
    mode: ChatMode | None,
    tool_name: str,
    *,
    tool_scopes: Mapping[str, Any] | None,
    connection_tool: bool = False,
    core: bool = True,
) -> str | None:
    """Why this mode will not let this tool be called, or None.

    None means "no opinion here" -- never "allowed". The frame, the narrowing
    and the value threshold all still have their say afterwards; this only ever
    subtracts.

    The two flags answer different questions, and a runtime caller passes
    both explicitly -- neither implies the other:

    * `connection_tool=True` says the call is NOT an edition call (the PEP
      passes `not edition_call`; a connection listing passes True). A
      registered edition tool is classified by its own `writes` flag unless
      this is set: then an edition tool of the same name must not lend the
      call a read classification it does not have. Left False, an edition
      tool is classified by `writes` alone, whatever a connection's scopes
      say about the name.
    * `core=False` says the name is not the CORE tool of that name (a routed
      `<connection>.todo_write`, or any non-core name -- every edition tool
      included, since no edition name is a core name). A core name with
      `core=False` is classified by its scopes, like any other connection
      tool -- its bare name says nothing about whether it writes.

    The defaults (`connection_tool=False`, `core=True`) fit a bare core-tool
    name only, which is how the gateway's core branches and the isolated
    shell's local tools ask.
    """
    if mode is None:
        return None
    if not mode.allows_tools:
        return (
            f"/{mode.key} answers without tools -- {tool_name} is not available for this "
            "turn. Answer from the conversation, or say what you would need to look up."
        )
    if mode.allows_writes:
        return None
    # Deferred: control_tools imports this module at load time.
    from oc8.agent.control_tools import CONTROL_TOOL_NAMES
    from oc8.edition.tools import edition_tool_writes

    # Not gated on `core`: an edition name is never a core name, so `core` is
    # False for every edition call -- gating on it discarded the edition's own
    # classification (read tools refused under /plan; a writing tool a
    # connection's scopes list as read let through).
    edition_writes = None if connection_tool else edition_tool_writes(tool_name)
    if edition_writes is not None:
        writes = edition_writes
    elif (
        tool_name in mode.permitted_writes
        and tool_name in CONTROL_TOOL_NAMES
        and core
        # The connection's own scopes classify this name: its tool, not the core one.
        and not any(
            isinstance(names, list | tuple) and tool_name in names
            for names in (tool_scopes or {}).values()
        )
    ):
        # Exempt from this mode's removal (Agent mode keeps ask_user and
        # propose_agent). Still "no opinion", never "allowed" -- and only for
        # the core tool of that name (Ruling A8): an edition tool was
        # classified above, and the agent's own connection tool of that name
        # is not lent the exemption.
        return None
    elif tool_name in WRITING_CONTROL_TOOLS:
        writes = True
    elif core and tool_name in CONTROL_TOOL_NAMES:
        # A core tool is classified by name, not by scopes -- it sits on no
        # connection, and the gateway asks with `tool_scopes=None`.
        writes = False
    else:
        writes = required_right(tool_name, tool_scopes) != "read"
    if writes:
        return (
            f"/{mode.key} changes nothing -- {tool_name} is withheld for this turn. "
            "Describe what you would do with it instead, and the operator can send "
            "the same request again with /do to carry it out."
        )
    return None
