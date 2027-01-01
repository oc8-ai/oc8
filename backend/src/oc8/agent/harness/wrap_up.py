"""The guaranteed final answer of a chat turn (spec §11.1).

A chat turn must end with something the person can read. Two ends used to
leave them with nothing: the step loop running out ("Reached step limit." as
the reply) and a last step that wrote no text after the turn's tool calls
("no answer"). Both runtimes then make one more completion WITHOUT tools on
the same route, and its text becomes the reply; when that fails or is empty,
the reply is a short localized line with a link to the run.

Pure and DB-free, shared by the in-process engine and the isolated runtime's
/step so the two cannot drift.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from oc8.agent.harness.prompts import answer_cut_off_line, wrap_up_fallback, wrap_up_instruction
from oc8.agent.harness.stages.a_compaction import prompt_token_fallback
from oc8.modelrouter.streaming import StreamEndedEarly, StreamStalled, estimate_tokens
from oc8.modelrouter.types import CompletionResult, NeutralMessage, Usage

_ARGS_PREVIEW_CHARS = 300


def is_followup(context: Mapping[str, Any] | None) -> bool:
    """A Copilot follow-up run (`context.followup`, design §7a): a chat run
    the person did not just write, which may end quietly."""
    return isinstance((context or {}).get("followup"), dict)


def step_limit_wrap_up_applies(source: str | None, context: Mapping[str, Any] | None) -> bool:
    """Whether a run that ran out of steps answers with the wrap-up instead of
    the bare step-limit line: every chat run, follow-ups included -- a
    follow-up that ran out has a person to tell what it found. `context` is
    accepted for symmetry with `wrap_up_applies`."""
    del context
    return source == "chat"


def wrap_up_applies(source: str | None, context: Mapping[str, Any] | None) -> bool:
    """A chat turn someone waits for. Not a run of another source, and not a
    quiet follow-up: one of those may end empty on purpose (design §7a.3)."""
    if source != "chat":
        return False
    return not is_followup(context)


#: Characters per token assumed when sizing the wrap-up request (low on
#: purpose: code, numbers and German run shorter than English prose), and the
#: share of the model's window it may fill -- the rest is for the answer.
_CHARS_PER_TOKEN = 3
_WINDOW_SHARE = 0.75
_OMITTED = "[{n} earlier steps omitted to fit]"


def wrap_up_char_budget(context_window_tokens: int) -> int:
    """How many characters the wrap-up request may hold for a model with this
    context window (`ModelCaps.context_window_tokens`)."""
    return int(max(1, context_window_tokens) * _WINDOW_SHARE * _CHARS_PER_TOKEN)


def wrap_up_messages(
    messages: Sequence[NeutralMessage],
    *,
    context_window_tokens: int = 128_000,
    question_text: str | None = None,
    facts: str | None = None,
) -> list[NeutralMessage]:
    """The transcript as plain text turns plus the wrap-up instruction.

    A provider may refuse tool-call blocks in a request that offers no tools,
    so each call becomes a line in its assistant turn and each result a user
    turn naming the tool. Provider replay blocks belong to those calls and are
    dropped with them. Adjacent turns of one role are then merged (parallel
    results, the last result and the instruction), as strict providers
    require alternating turns, and a transcript over the model's window
    (`wrap_up_char_budget`) loses its oldest turns -- earlier chat turns
    first, then this turn's oldest steps; never the system prompt or this
    turn's question. `question_text` is what the person wrote this turn
    (`turn_message`): the question is the latest user turn holding it --
    harness reminders and operator messages are user turns too -- else,
    without it, the latest user turn. `facts` is said with the instruction: what
    the answer must not promise (`RunPreamble.web_facts`)."""
    # One flat turn per message, so this index holds in `flat` too.
    question = _question_index(messages, question_text)
    flat: list[NeutralMessage] = []
    for message in messages:
        if message.role == "tool":
            flat.append(
                NeutralMessage(
                    role="user",
                    content=f"[Result of {message.name or 'a tool'}]\n{_text_of(message)}",
                )
            )
            continue
        if message.role == "assistant" and message.tool_calls:
            lines = [_text_of(message)] if _text_of(message) else []
            for call in message.tool_calls:
                args = json.dumps(call.arguments, sort_keys=True, default=str)
                if len(args) > _ARGS_PREVIEW_CHARS:
                    args = args[: _ARGS_PREVIEW_CHARS - 1] + "…"
                lines.append(f"[Called {call.name} {args}]")
            flat.append(NeutralMessage(role="assistant", content="\n".join(lines)))
            continue
        flat.append(
            NeutralMessage(
                role=message.role,
                content=message.content,
                cache_breakpoint=message.cache_breakpoint,
            )
        )
    closing = " ".join(filter(None, (wrap_up_instruction(), facts)))
    flat.append(NeutralMessage(role="user", content=closing))
    return _merge_roles(_tail_cut(flat, question, wrap_up_char_budget(context_window_tokens)))


def _size(message: NeutralMessage) -> int:
    return len(message.content) if isinstance(message.content, str) else len(_text_of(message))


def _tail_cut(flat: list[NeutralMessage], question: int, budget: int) -> list[NeutralMessage]:
    """Keep the system turns, this turn's question and as many of the latest
    other turns as fit, in their order; one line says how many were left
    out. `question` is the index of the person's message (-1: none). The
    instruction at the end is always kept."""
    if sum(_size(msg) for msg in flat) <= budget:
        return flat
    pinned = {i for i, msg in enumerate(flat) if msg.role == "system" or i == question}
    pinned.add(len(flat) - 1)
    room = budget - sum(_size(flat[i]) for i in pinned)
    keep = set(pinned)
    for i in range(len(flat) - 1, -1, -1):
        if i in pinned:
            continue
        if _size(flat[i]) > room:
            break
        keep.add(i)
        room -= _size(flat[i])
    # One line per gap, at the gap, with that gap's count.
    out: list[NeutralMessage] = []
    gap = 0
    for i, msg in enumerate(flat):
        if i not in keep:
            gap += 1
            continue
        if gap:
            out.append(NeutralMessage(role="user", content=_OMITTED.format(n=gap)))
            gap = 0
        out.append(msg)
    return out


def _question_index(messages: Sequence[NeutralMessage], question_text: str | None) -> int:
    users = [i for i, msg in enumerate(messages) if msg.role == "user"]
    needle = (question_text or "").strip()
    if needle:
        for i in reversed(users):
            if needle in _text_of(messages[i]):
                return i
    return users[-1] if users else -1


def _merge_roles(flat: list[NeutralMessage]) -> list[NeutralMessage]:
    """Adjacent text turns of one role as one turn. A turn with images (list
    content) is left as it is."""
    out: list[NeutralMessage] = []
    for message in flat:
        prev = out[-1] if out else None
        if (
            prev is not None
            and prev.role == message.role
            and message.role != "system"
            and isinstance(prev.content, str)
            and isinstance(message.content, str)
        ):
            out[-1] = NeutralMessage(
                role=prev.role,
                content=f"{prev.content}\n\n{message.content}",
                cache_breakpoint=prev.cache_breakpoint,
            )
            continue
        out.append(message)
    return out


def _text_of(message: NeutralMessage) -> str:
    if isinstance(message.content, str):
        return message.content
    return "\n".join(str(getattr(part, "text", "")) for part in message.content).strip()


# Common German function words: enough to tell a German turn from an English
# one, which is all the fallback line needs. oc8 keeps no person's UI language
# server side.
_GERMAN_WORDS = frozenset(
    "der die das und ist nicht ich du sie wir ihr was wie wo wer wann warum welche "
    "welcher welches ein eine einen einem einer mit für auf sind bitte kannst "
    "können kann mir mich uns im beim zum zur vom von den dem des noch auch oder "
    "aber wenn dass gibt habe hast hat bin bist sein wird werden soll muss "
    "nach bei über unter schon jetzt hier dort danke hallo viele gut".split()
)
_WORD = re.compile(r"[a-zäöüß]+")


def person_language(text: str) -> str:
    """'de' when the person's turn reads German, else 'en' (the default).

    Decided by German function words: two of them, or one that is a large
    part of a short turn. An umlaut alone is not German -- a name like
    "Jürgen" in an English sentence -- it only tips a turn that already has
    a German word."""
    words = _WORD.findall(text.lower())
    if not words:
        return "en"
    hits = sum(1 for word in words if word in _GERMAN_WORDS)
    if hits == 0:
        return "en"
    if any(ch in text for ch in "äöüßÄÖÜ"):
        hits += 1
    return "de" if hits >= 2 or hits / len(words) >= 0.3 else "en"


def wrap_up_reply(
    text: str | None, *, turn_text: str, run_id: uuid.UUID | None, plain: bool = False
) -> str:
    """The wrap-up completion's text, or the localized line when it is empty.
    `plain` for a messenger door (`chat_channel`), which cannot open oc8's
    in-app run link: the line then names the run in words."""
    if text and text.strip():
        return text
    return wrap_up_fallback(person_language(turn_text), None if plain else run_id)


def fallback_terms(context: Mapping[str, Any] | None) -> tuple[str, bool]:
    """What the fallback line is chosen from: the person's own message of the
    turn (the isolated runtime's `task` is the whole transcript) and whether
    the turn came through a messenger."""
    ctx = context or {}
    said = ctx.get("turn_message") if "turn_message" in ctx else ctx.get("task")
    return str(said or ""), bool(ctx.get("chat_channel"))


@dataclass(frozen=True)
class RouteTerms:
    """What the Auto router judges a run's step by, the same in every runtime."""

    #: The person's own message of a chat turn, else the run's task text.
    turn_text: str
    #: The text held by files sent with this turn (`chat.files_kb`).
    attached_chars: int
    #: False for a chat turn: it is judged on its own, so the agent's tier
    #: remembered from earlier runs is neither applied to it nor learned from it.
    use_affinity: bool


def route_terms(
    context: Mapping[str, Any] | None, *, source: str | None, task_text: str
) -> RouteTerms:
    """The Auto router's terms for a run (`resolve_auto_config`). A chat turn
    sent with nothing typed is judged as nothing typed -- by the size of its
    files alone -- never by what the run appended."""
    ctx = context or {}
    turn_text = (
        str(ctx.get("turn_message") or "")
        if "turn_message" in ctx
        else (fallback_terms(ctx)[0] or task_text)
    )
    return RouteTerms(
        turn_text=turn_text,
        attached_chars=int(ctx.get("attached_chars") or 0),
        use_affinity=source != "chat",
    )


def is_empty_step(result: CompletionResult) -> bool:
    """A step that wrote nothing and called nothing, and finished for no
    reason that explains it: asked once more on a chat turn (empty-answer
    round). A refusal would be refused again, and a step cut off by the
    answer budget already had its own retry with a larger one."""
    return (
        not result.tool_calls
        and not (result.text or "").strip()
        and result.stop_reason not in ("refusal", "length")
    )


def no_answer(provider: str, model: str, usage: Usage | None = None) -> CompletionResult:
    """The step a stream that closed before answering stands for
    (`StreamEndedEarly`): empty. `usage` is what the abandoned call is booked
    with (`abandoned_usage`); usually nothing was reported and nothing is."""
    return CompletionResult(
        text="", tool_calls=[], usage=usage or Usage(), stop_reason="ended_early",
        provider=provider, model=model,
    )  # fmt: skip


def provider_gave_up(exc: StreamEndedEarly, *, waited_s: float, stall_seconds: float) -> bool:
    """Whether asking the same model again would only repeat the wait: it
    went silent (`StreamStalled`), or it closed the stream only after more
    than the stall limit. Then a chat turn is not asked again and gets no
    wrap-up call -- each would cost the person the same wait once more --
    and answers with the fallback line. A stream that closed quickly was a
    hiccup, and that step is asked once more as before."""
    if isinstance(exc, StreamStalled):
        return True
    return stall_seconds > 0 and waited_s > stall_seconds


def abandoned_model(exc: StreamEndedEarly, provider: str, model: str) -> tuple[str, str]:
    """The (provider, model) an abandoned call is booked on: the one that was
    streaming when it was given up, which after a fallback is not the one the
    step started with (`provider`, `model`). Those stand in when the stream
    sent nothing that named its model."""
    partial = exc.partial
    if partial is not None and partial.provider and partial.model:
        return partial.provider, partial.model
    return provider, model


def abandoned_usage(exc: StreamEndedEarly, messages: Sequence[NeutralMessage]) -> Usage | None:
    """What to book for a call that was given up, or None for nothing.

    The provider's own figure when one arrived (some report the input tokens
    at the start of a stream), with the output estimated from the text when
    it reported none yet. With text but no figure at all, both sides are
    estimated, as the LLM gateway does for a stream that reported nothing.
    A call that sent neither is booked with nothing: whether the provider
    counted it cannot be known here, so such calls are under-counted."""
    partial = exc.partial
    if partial is None:
        return None
    reported = partial.usage
    if reported.tokens_in or reported.tokens_out:
        return replace(reported, tokens_out=reported.tokens_out or estimate_tokens(partial.text))
    if partial.text:
        return Usage(
            tokens_in=prompt_token_fallback(list(messages)),
            tokens_out=estimate_tokens(partial.text),
        )
    return None


def cut_off_answer(
    exc: StreamEndedEarly,
    *,
    provider: str,
    model: str,
    messages: Sequence[NeutralMessage],
    turn_text: str,
) -> CompletionResult | None:
    """The step a stall in the middle of an answer stands for on a chat turn,
    or None when no text had been written (`StreamStalled.after_text`).

    The person has already read the text, so it stays the answer, with one
    line in their language saying it was cut off; asking again would put a
    second answer after half a first one. Tool calls of the abandoned stream
    are dropped: the model never finished deciding on them."""
    partial = exc.partial
    if not isinstance(exc, StreamStalled) or not exc.after_text or partial is None:
        return None
    if not partial.text.strip():
        return None
    note = answer_cut_off_line(person_language(turn_text))
    return CompletionResult(
        text=f"{partial.text.rstrip()}\n\n{note}",
        tool_calls=[],
        usage=abandoned_usage(exc, messages) or Usage(),
        stop_reason="stalled",
        provider=partial.provider or provider,
        model=partial.model or model,
        reasoning=partial.reasoning,
    )


def given_up_step(
    exc: StreamEndedEarly,
    *,
    provider: str,
    model: str,
    messages: Sequence[NeutralMessage],
    turn_text: str,
    waited_s: float,
    stall_seconds: float,
) -> tuple[CompletionResult, bool, str]:
    """What an abandoned stream means for a chat turn, for both runtimes:
    `(result, model_silent, live_note)`.

    `result` stands for the step: the text written so far plus the cut-off
    line (`cut_off_answer`), else an empty step (`no_answer`), either one
    booked with `abandoned_usage`. `model_silent` says nothing more may be
    asked of the model this turn -- no second ask, no cascade check, no
    wrap-up (`provider_gave_up`; always after a cut-off answer).
    `live_note` is what the live view has not shown yet: the cut-off line."""
    cut = cut_off_answer(
        exc, provider=provider, model=model, messages=messages, turn_text=turn_text
    )
    if cut is not None:
        written = exc.partial.text.rstrip() if exc.partial is not None else ""
        return cut, True, cut.text[len(written) :]
    silent = provider_gave_up(exc, waited_s=waited_s, stall_seconds=stall_seconds)
    booked_on = abandoned_model(exc, provider, model)
    return no_answer(*booked_on, abandoned_usage(exc, messages)), silent, ""
