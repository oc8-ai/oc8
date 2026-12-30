"""What a messenger shows of a request, and what a yes given there is a yes to.

Somebody approves on a phone what they read there. So the message shows all of what would
happen, or it offers no approval; and its buttons carry a mark that stands for exactly that
content, so that a yes counts for nothing else.

Nothing here knows a system: a held call is shown as what it is, its tool and every
argument, in full.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import unicodedata
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Final

from oc8 import models as m
from oc8.agent.decision_followup import option_labels
from oc8.approvals.repo import HELD_ON_NAME, RULE_LIMIT_KEY
from oc8.channels.notice import (
    ApprovalNotice,
    ChannelCapabilities,
    NoticeField,
    outranks,
)
from oc8.channels.secrets_shown import safe_text, safe_value
from oc8.channels.shown import (
    _TOGETHER,
    _is_invisible,
    _looks,
    _script_of,
    clean,
    one_line,
)
from oc8.previews.card import held_files

logger = logging.getLogger(__name__)

#: All a notice says to somebody who may not read the card.
WAITS: Final = "Eine Entscheidung wartet"

_MARK_LENGTH: Final = 10
#: What is written onto a card after it was raised and is no part of what is asked. Whatever
#: is not named here changes the mark: a yes too few is asked again, one too many is not.
_WRITTEN_LATER: Final = frozenset(
    {
        "channel_handles",
        "previews",
        "preview_notes",
        "edited_arguments",
        "card_rule",
        "private_words",
        "world_place",
        "shown_again",
        RULE_LIMIT_KEY,
    }
)
#: Cards that say in their words all there is to them.
_SAID_IN_WORDS: Final = frozenset({"decision", "flow_approval"})


def only_in_oc8(approval: m.ApprovalRequest) -> bool:
    """Whether the kind of card takes a right nobody has on a phone: what lifts a stop, or
    brings somebody or something new to work. It goes there as a hint, without a button."""
    from oc8.approvals.service import EFFECT_PERMISSIONS

    return EFFECT_PERMISSIONS.get(approval.action_type) is not None


@dataclass(frozen=True)
class CardContent:
    """What a card would have somebody approve."""

    fields: tuple[NoticeField, ...]
    #: False: something of it is not shown, so that it cannot be approved from what is.
    complete: bool


def _payload(approval: m.ApprovalRequest) -> dict[str, Any]:
    return approval.payload if isinstance(approval.payload, dict) else {}


#: Texts that would read like a value that is none.
_NO_WORDS: Final = frozenset({"", '""', "true", "false", "null", "[]", "{}"})


def _said(value: Any) -> str:
    if isinstance(value, str) and value not in _NO_WORDS:
        return value
    return json.dumps(value, ensure_ascii=False, default=str)


def _named(key: Any) -> str:
    """The name of an argument, a blank one so that it is seen."""
    name = str(key)
    return name if name.strip() else json.dumps(name)


def _flat(value: Any, label: str) -> Iterator[NoticeField]:
    """Every value in `value` on its own, under the way that leads to it."""
    if isinstance(value, Mapping) and value:
        for key, inner in value.items():
            yield from _flat(inner, f"{label}.{_named(key)}")
    elif isinstance(value, list) and value:
        for number, inner in enumerate(value, 1):
            yield from _flat(inner, f"{label} {number}")
    else:
        yield NoticeField(label=label, value=_said(value))


#: oc8's own word where a card names something it cannot tell.
_NOT_KNOWN: Final = "not known"


def _system(payload: Mapping[str, Any]) -> str | None:
    """The name the person knows the system by, and the connection's where that is another:
    there may be two of one system. oc8's own for a tool of core, which is held on no
    connection and says so. None: not known."""
    info = payload.get("direct_access")
    own = info if isinstance(info, Mapping) else {}
    name, label = str(payload.get(HELD_ON_NAME) or ""), str(own.get("label") or "")
    if label and name and label.casefold() != name.casefold():
        return f"{label} ({name})"
    if label or name:
        return label or name
    return "oc8" if payload.get("connection_id", "") is None else None


def _login(info: Mapping[str, Any]) -> str | None:
    """Whose login a call of somebody's own runs on (`connections.access.account_of`), said so
    that it is true for whoever reads it: the department's approvers may too. None: not known."""
    name = str(info.get("member_name") or "").strip()
    if info.get("account") == "own" and name:
        return f"{name}'s own"
    return "the organisation's" if info.get("account") == "organisation" else None


#: The arguments of the tools of the web, in the words a person knows.
_WEB_WORDS: Final[Mapping[str, str]] = {"url": "Address", "query": "Search words"}


def _reads(label: str) -> str:
    """What a label reads like at a glance, its number aside: there is a "File 2"."""
    return _looks(re.sub(r"[\s\d]+$", "", label))


#: Labels of oc8's own, above the arguments.
_OUR_LABELS: Final = frozenset(map(_reads, ("System", "Login", "Tool", "File")))


def _arguments(shown: Mapping[str, Any], *, web: bool) -> Iterator[NoticeField]:
    """The arguments of a call, each under its own name. One that reads like a line of oc8's
    is said to be an argument; a name gets our word only if no other argument has it."""
    ours = _OUR_LABELS | ({_reads(word) for word in _WEB_WORDS.values()} if web else set())
    taken = {_reads(str(key)) for key in shown}
    words = {k: v for k, v in _WEB_WORDS.items() if web and _reads(v) not in taken}
    for key, value in shown.items():
        word = words.get(key)
        for each in _flat(value, word or _named(key)):
            if word is None and _reads(each.label) in ours:
                each = replace(each, label=f'argument "{each.label}"')
            yield each


def _scripts(name: str) -> set[str]:
    """What its letters are written in; "" for one that is nobody's ordinary writing."""
    return {
        _script_of(char)
        for char in unicodedata.normalize("NFC", name)
        if unicodedata.category(char)[0] in "LM"
    }


def _is_what_it_looks_like(name: str) -> bool:
    """Not a name with something invisible in it, or a letter of another script."""
    scripts = _scripts(name)
    return not any(map(_is_invisible, name)) and (
        "" not in scripts and (len(scripts) <= 1 or any(scripts <= usual for usual in _TOGETHER))
    )


def _names(value: Any) -> Iterator[str]:
    if isinstance(value, Mapping):
        for key, inner in value.items():
            yield str(key)
            yield from _names(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from _names(inner)


def _told_apart(theirs: Sequence[NoticeField]) -> tuple[list[NoticeField], bool]:
    """The arguments, those whose names look alike quoted and with a number, and whether that
    tells them apart: not if they are the same to the eye, or of different scripts."""
    alike: dict[str, list[int]] = {}
    for place, each in enumerate(theirs):
        if looks := _looks(each.label):
            alike.setdefault(looks, []).append(place)
    out, apart = list(theirs), True
    for places in alike.values():
        if len(places) == 1:
            continue
        labels = [theirs[place].label for place in places]
        apart = apart and len({one_line(label) for label in labels}) == len(labels)
        apart = apart and len({frozenset(_scripts(label)) for label in labels}) == 1
        for number, place in enumerate(places, 1):
            quoted = json.dumps(theirs[place].label, ensure_ascii=False)
            out[place] = replace(theirs[place], label=f"{quoted} ({number})")
    return out, apart


def _held_call(payload: Mapping[str, Any]) -> CardContent:
    arguments = payload.get("arguments")
    # Compared under their own names, before any of them is said in another word.
    shown = safe_value(arguments)
    raw = payload.get("direct_access")
    info = raw if isinstance(raw, Mapping) else None
    # The web needs no login. The department's card after a person's is one too.
    web = info is not None and bool(info.get("web_scope"))
    system, tool = _system(payload), str(payload.get("tool") or "")
    ours, known = [NoticeField("System", system or _NOT_KNOWN)], bool(system and tool)
    if info is not None and not web:
        login = _login(info)
        ours.append(NoticeField("Login", login or _NOT_KNOWN))
        known = known and login is not None
    ours.append(NoticeField("Tool", tool or _NOT_KNOWN))
    files, whole = held_files(payload)
    safe = [(label, safe_text(value)) for label, value in files]
    ours += [NoticeField(label, value) for label, value in safe]
    theirs, apart = _told_apart(
        list(_arguments(shown, web=web)) if isinstance(shown, Mapping) else []
    )
    fields = (*ours, *theirs)
    # Two that read the same say neither which is which nor that there are two.
    labels = [one_line(each.label) for each in fields]
    return CardContent(
        fields,
        known
        and isinstance(arguments, Mapping)
        and shown == arguments
        and whole
        and safe == files
        and apart
        and all(map(_is_what_it_looks_like, _names(arguments)))
        and len(set(labels)) == len(labels),
    )


def card_content(approval: m.ApprovalRequest) -> CardContent:
    """What `approval` would do, for a messenger: of a held call the system, the tool, its
    files and every argument in its order. A value that carries a secret is not shown. Whose
    login it runs on is part of it, if it is a person's call: what is not known, or cannot be
    told from the fields again, makes it incomplete."""
    payload = _payload(approval)
    if approval.action_type == "tool_send":
        return _held_call(payload)
    if approval.action_type == "memory_write":
        note = str(payload.get("content") or "")
        shown_note = safe_text(note)
        fields = (
            NoticeField("Tier", str(payload.get("tier") or "")),
            NoticeField("Note", shown_note),
        )
        return CardContent(fields, bool(note) and shown_note == note)
    return CardContent((), approval.action_type in _SAID_IN_WORDS)


def _canonical(value: Any) -> Any:
    """The same before and after the database, which keeps no order of keys and does not
    tell 100.0 from 100."""
    if isinstance(value, Mapping):
        return {str(key): _canonical(inner) for key, inner in value.items()}
    if isinstance(value, list | tuple):
        return [_canonical(inner) for inner in value]
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def content_mark(approval: m.ApprovalRequest) -> str:
    """Stands for what a yes to `approval` would be a yes to, as it is now: another card,
    another argument, another system or login, other options or an other order of them have
    another mark. Of the original, also where a messenger shows it changed or in part."""
    payload = {k: v for k, v in _payload(approval).items() if k not in _WRITTEN_LATER}
    said = json.dumps(
        [
            str(approval.id),
            approval.action_type,
            approval.title or "",
            approval.detail or "",
            approval.amount_text or "",
            approval.record_url or "",
            _canonical(payload),
        ],
        sort_keys=True,
        default=str,
    )
    digest = hashlib.sha256(said.encode("utf-8", "surrogatepass")).digest()
    return base64.b32encode(digest).decode()[:_MARK_LENGTH]


def answer_shown(
    approval: m.ApprovalRequest, *, mark: str, option: str | None, option_index: int | None
) -> str | None:
    """The answer a yes from a messenger gives to `approval`, by its key; None for a card
    without answers. `approval` is locked and read afresh. Raises `NotAsShown` for a yes to
    anything but what the card says now, and `NoSuchAnswer` for one that names no answer."""
    from oc8.approvals.service import NoSuchAnswer, NotAsShown

    # First: a place in a list means something only for the list it was shown with.
    if not hmac.compare_digest(mark.encode(), content_mark(approval).encode()):
        raise NotAsShown(had_mark=bool(mark))
    keys = list(option_labels(approval)) if approval.action_type == "decision" else []
    if not keys and option is None and option_index is None:
        return None
    if (option is None) == (option_index is None):
        raise NoSuchAnswer
    if option_index is not None:
        if isinstance(option_index, bool) or not 0 <= option_index < len(keys):
            raise NoSuchAnswer
        return keys[option_index]
    if option not in keys:
        raise NoSuchAnswer
    return option


def _withheld(notice: ApprovalNotice) -> ApprovalNotice:
    """The title too, unless what it stands over is of the usual kind: a run wrote it."""
    hint = notice.redacted()
    return hint if not outranks(notice.classification, "internal") else replace(hint, title=WAITS)


def for_channel(
    notice: ApprovalNotice,
    caps: ChannelCapabilities,
    *,
    text_size: Callable[[ApprovalNotice], int] | None = None,
    hint: tuple[str, str] | None = None,
    unread: str | None = None,
) -> ApprovalNotice:
    """What a channel may be given of a request, for one person: the only place that says
    so, for the announcement and for closing it alike, and the last one before the channel.

    `text_size`: the channel's own (`channels.base`). `hint`: a rule suggestion for this
    person, and its link. `unread`: the line for somebody who may not read what the card
    says, whatever the channel is cleared for."""
    if notice.content_withheld:  # nothing to decide there (`only_in_oc8`)
        hint_only = _withheld(notice)
        return clean(replace(hint_only, title=unread) if unread is not None else hint_only)
    if unread is not None:
        return clean(notice.without_content(unread))
    if notice.classification == "restricted" or outranks(
        notice.classification, caps.max_classification
    ):
        # Still sent, without the content. That something is waiting is the
        # whole value of the channel; WHAT it is can wait for a screen that is
        # allowed to show it.
        return clean(_withheld(notice))
    bare = clean(notice)
    hinted = clean(replace(notice, hint=hint[0], hint_url=hint[1])) if hint else bare
    limit = _limit(caps, text_size, bare)
    if limit is None:
        # How much it shows is not known, so nobody can be sure of having read it all.
        return _only_reject(hinted)
    if bare.may_approve and bare.mark and caps.returns_mark and caps.supports_options:
        for whole in (hinted, bare):
            if limit(whole):
                return whole
    for whole in (hinted, bare):
        if limit(_only_reject(whole)):
            return _only_reject(whole)
    return _beginning(_only_reject(bare), limit)


def _only_reject(notice: ApprovalNotice) -> ApprovalNotice:
    return replace(notice, may_approve=False, mark="")


def _limit(
    caps: ChannelCapabilities,
    text_size: Callable[[ApprovalNotice], int] | None,
    notice: ApprovalNotice,
) -> Callable[[ApprovalNotice], bool] | None:
    """Whether a notice fits into one message of the channel, or None if it cannot say."""
    if caps.max_text <= 0 or text_size is None:
        return None
    try:
        text_size(notice)
    except Exception:
        logger.warning("a channel could not say how long a message is", exc_info=True)
        return None
    return lambda shown: text_size(shown) <= caps.max_text


def _beginning(notice: ApprovalNotice, fits: Callable[[ApprovalNotice], bool]) -> ApprovalNotice:
    """As much of the beginning as fits, and it says where it ends."""
    low, high = 0, _length(notice)
    best = replace(_cut(notice, 0), title=WAITS)
    while low <= high:
        middle = (low + high) // 2
        shown = _cut(notice, middle)
        if fits(shown):
            best, low = shown, middle + 1
        else:
            high = middle - 1
    return best


def _length(notice: ApprovalNotice) -> int:
    return (
        len(notice.title)
        + len(notice.amount_text)
        + len(notice.detail)
        + sum(len(f.label) + len(f.value) for f in notice.fields)
        + sum(len(o.label) + len(o.detail) for o in notice.options)
    )


def _cut(notice: ApprovalNotice, room: int) -> ApprovalNotice:
    """The first `room` characters: the title, what would happen, the answers and then what
    is said about it, as a message has them. An answer is there whole or not at all."""
    left = room

    def take(text: str) -> str:
        nonlocal left
        kept = text if len(text) <= left else f"{text[: max(left, 0)]}…"
        left -= len(text)
        return kept

    title, amount = take(notice.title), take(notice.amount_text) if notice.amount_text else ""
    fields = []
    for each in notice.fields:
        if left <= len(each.label):
            break
        fields.append(replace(each, label=take(each.label), value=take(each.value)))
    options = []
    for option in notice.options:
        left -= len(option.label) + len(option.detail)
        if left < 0:
            break
        options.append(option)
    detail = take(notice.detail) if notice.detail and left > 0 else ""
    return replace(
        notice,
        title=title,
        amount_text=amount,
        fields=tuple(fields),
        detail=detail,
        options=tuple(options),
        record_url="",
    )
