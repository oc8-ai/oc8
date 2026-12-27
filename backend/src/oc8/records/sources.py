"""The records behind an answer, by number: a tool's answer names a number next to each
record (`CITE_FIELD`), the model cites it as `[3]`, and oc8 puts the record behind it.

A run has one row of numbers, shared with its web hits, and a record keeps its number for
as long as the run lasts. What a number stands for is kept on the run and, for a cited
one, on the chat message, each with the entries it was read under
(`data_rights.touched`): `chat.told.shown_parts` judges by them who gets it. The model
chooses a number and never an address.

Only a chat message lists its sources. Everywhere else the number is put into words for
whoever the run answers to, as far as they may see the record (`worded`), so that a bare
one leaves the chat nowhere.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePath
from typing import TYPE_CHECKING, Any, Final, Literal
from urllib.parse import quote, urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.data_rights.touched import AREAS_KEY, READ_BY_KEY, entries_of, read_by, system_key
from oc8.db.savepoints import contained
from oc8.records.citations import citations, cited_numbers, defined_numbers
from oc8.records.links import _item_ref, records_in, safe_url, without_replay_note
from oc8.runtime.fencing import one_line

if TYPE_CHECKING:
    from oc8.data_rights.decide import DataCheck

logger = logging.getLogger(__name__)

#: Next to a record in a tool's answer: how it is cited.
CITE_FIELD: Final = "oc8_cite"
#: In a run's context: the records that have a number.
RECORDS_KEY: Final = "record_sources"
#: In a run's context: the last number given. A web hit is gone once it was cited.
LAST_KEY: Final = "last_source_number"
KIND: Final = "record"
#: Of a stored source that has no name yet.
_UNNAMED: Final = "unnamed"
#: How many records of one tool answer get a number: a list would use them all up.
MOST_PER_ANSWER: Final = 10
#: A citation has two digits, here and in the chat (`chat-markdown.tsx`).
_HIGHEST: Final = 99
_NAME_CHARS: Final = 80
_NUMBERED: Final = re.compile(
    rf',?\s*"{CITE_FIELD}": ?"\[\d+\]"'
    rf"|In your answer, cite each record [^\n]* {CITE_FIELD}[^\n]*\n?"
)
_MARKUP: Final = re.compile(r"(?i)\w+://|www\.|[\[\]()<>`|\\]+")


@dataclass(frozen=True)
class Source:
    """A record that can be cited."""

    #: Which record it is, whatever tool gave it (`record_key`).
    key: str
    title: str
    url: str
    system: str
    #: What a run holds that read it.
    entries: frozenset[str]
    #: Whether `title` is what the record is called, and not only its kind and id.
    named: bool = True

    def __str__(self) -> str:
        """As long as its number at the most, for whoever has to measure it."""
        return "[00]"


def record_key(system: str, place: str, entity: str, record_id: str) -> str:
    """`system` as `data_rights.touched.system_key` names it, `place` as
    `world.sources.place_of`: two databases of a system have the same ids."""
    return "|".join((system, place, entity, record_id))


def how_to_cite(example: str) -> str:
    return (
        f"In your answer, cite each record it relies on by its {CITE_FIELD}, e.g. {example}; "
        "never in files, records, mails or tasks."
    )


def without_numbers(result: str) -> str:
    """A tool's answer for another run, which gives its own numbers."""
    return _NUMBERED.sub("", result)


# ----------------------------------------------------------------------------- numbers


def next_number(context: Mapping[str, Any]) -> int:
    """The first number of a run that stands for nothing yet."""
    taken = [context.get(LAST_KEY), *(item.get("n") for item in run_sources(context))]
    return max([0, *(n for n in taken if isinstance(n, int))]) + 1


async def give_numbers(
    db: AsyncSession,
    run: m.AgentRun,
    found: Iterable[Source],
    ctx: dict[str, Any] | None = None,
) -> dict[str, int]:
    """By key the numbers of the first of `found`, new ones for those that have none yet.
    One is missing where they have run out. `ctx`: the copy of the run's context that the
    caller stores as a whole."""
    from oc8.runtime.run_context import merge_context

    first = list({source.key: source for source in found}.values())[:MOST_PER_ANSWER]
    if not first:
        return {}
    context = await _locked(db, run) if ctx is None else ctx
    known = _dicts(context.get(RECORDS_KEY))
    numbers = {str(one.get("key")): int(one["n"]) for one in known}
    n, free = next_number(context), _HIGHEST - _web_room(context)
    fresh: list[dict[str, Any]] = []
    named = False
    for source in first:
        if source.key in numbers or n > free:
            named = named or _took_name(known, source)
            continue
        numbers[source.key] = n
        fresh.append(
            {
                "n": n,
                "key": source.key,
                "title": source.title,
                "url": source.url,
                "system": source.system,
                AREAS_KEY: sorted(source.entries),
                READ_BY_KEY: sorted(read_by(run.agent_id, source.entries)),
                **({} if source.named else {_UNNAMED: True}),
            }
        )
        n += 1
    if fresh or named:
        patch = {RECORDS_KEY: [*known, *fresh], LAST_KEY: n - 1}
        if ctx is None:
            await merge_context(db, run, patch)
        else:
            ctx.update(patch)
    return {source.key: numbers[source.key] for source in first if source.key in numbers}


def _took_name(known: Iterable[dict[str, Any]], source: Source) -> bool:
    """Whether a record that was only a kind and an id has its name now: not one that was
    read with rights a reader of the source may not have."""
    for one in known:
        if one.get("key") == source.key and source.named and one.get(_UNNAMED):
            if source.entries <= entries_of(one):
                del one[_UNNAMED]
                one["title"] = source.title
                return True
    return False


async def _locked(db: AsyncSession, run: m.AgentRun) -> dict[str, Any]:
    """What numbers the run has given, nobody else giving one until the commit."""
    from oc8.agent.control_tools import WEB_SEARCH_HITS_KEY

    keys = (RECORDS_KEY, LAST_KEY, WEB_SEARCH_HITS_KEY, "parts")
    row = await db.execute(
        select(*(m.AgentRun.context[key].label(key) for key in keys))
        .where(m.AgentRun.id == run.id)
        .with_for_update()
    )
    return dict(row.mappings().one())


def _web_room(context: Mapping[str, Any]) -> int:
    """The numbers its web searches may still need: a hit without one is lost, and a
    record still has its link."""
    from oc8.agent.control_tools import MAX_WEB_SEARCHES_PER_RUN, WEB_SEARCH_HITS_KEY
    from oc8.websearch.providers import MAX_RESULTS

    given = len(_dicts(context.get(WEB_SEARCH_HITS_KEY)))
    return max(0, MAX_WEB_SEARCHES_PER_RUN * MAX_RESULTS - given)


async def number_records(
    db: AsyncSession,
    *,
    run: m.AgentRun | None,
    conn: m.McpConnection | None,
    login: uuid.UUID | None,
    check: DataCheck,
    tool: str,
    arguments: Mapping[str, Any],
    output: str,
    issued: Sequence[str],
    ctx: dict[str, Any] | None = None,
) -> tuple[str, str | None]:
    """A connection's `output` with a number next to its first records, and what to tell
    the model of them; None: it has none. After `links.enrich_and_remember`, which
    `issued` their links. `check`: the call's. `login`: what it ran on
    (`decide.login_key`). Never raises."""
    if run is None or conn is None or not issued:
        return output, None
    try:
        # A savepoint: a number is not worth the call.
        async with contained(db):
            return await _numbered(
                db, run, conn, login, check, tool, arguments, output, issued, ctx
            )
    except Exception as exc:
        # By its class only: a message may quote the record.
        logger.warning("records of %s got no numbers: %s", conn.name, type(exc).__name__)
        return output, None


async def _numbered(
    db: AsyncSession,
    run: m.AgentRun,
    conn: m.McpConnection,
    login: uuid.UUID | None,
    check: DataCheck,
    tool: str,
    arguments: Mapping[str, Any],
    output: str,
    issued: Sequence[str],
    ctx: dict[str, Any] | None,
) -> tuple[str, str | None]:
    # Deferred: both packages reach this module.
    from oc8.agent.tool_semantics import call_entity
    from oc8.data_rights.decide import entries_read

    entries = entries_read(conn, check)
    if entries is None:
        return output, None
    config = conn.config if isinstance(conn.config, dict) else {}
    spec = config.get("focus_spec") if isinstance(config.get("focus_spec"), dict) else None
    entity = call_entity(tool, dict(arguments), spec)
    body, note = without_replay_note(output)
    parsed = json.loads(body)
    links = set(issued)
    place = await _place(db, conn, login)
    found: list[tuple[dict[str, Any], Source]] = []
    for item in records_in(parsed, spec):
        # The system may have a field of that name: a number is oc8's word.
        item.pop(CITE_FIELD, None)
        if (url := item.get("oc8_url")) not in links:
            continue
        ref = _item_ref(item, spec) or str(url)
        name = _title(item, spec)
        title = name or f"{_label(entity, spec)} #{ref}"
        key = record_key(system_key(conn), place, entity, ref)
        found.append((item, Source(key, title, str(url), conn.name, entries, bool(name))))
    numbers = await give_numbers(db, run, (source for _, source in found), ctx)
    for item, source in found:
        if source.key in numbers:
            item[CITE_FIELD] = f"[{numbers[source.key]}]"
    told = how_to_cite(f"[{min(numbers.values())}]") if numbers else None
    return json.dumps(parsed, ensure_ascii=False) + note, told


async def _place(db: AsyncSession, conn: m.McpConnection, login: uuid.UUID | None) -> str:
    """Which database the ids of the call are of. Where nobody can tell, it is one of its
    own: a second number for a record is better than one for two."""
    from oc8.world.touches import place_of_call

    known = await place_of_call(db, conn, login) if login is not None else None
    return known[1] if known is not None else f"{conn.id}:{login}"


def _title(item: Mapping[str, Any], spec: Mapping[str, Any] | None) -> str:
    for name in (spec or {}).get("title_fields") or []:
        value = item.get(str(name))
        if isinstance(value, str) and value.strip():
            return one_line(value, _NAME_CHARS)
    return ""


def _label(entity: str, spec: Mapping[str, Any] | None) -> str:
    labels = (spec or {}).get("labels")
    return str(labels.get(entity, entity)) if isinstance(labels, dict) else entity


# ------------------------------------------------------------------- what is behind them


def run_sources(context: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """All that a number of the run stands for, each number once: what an edition's tools
    listed, its web hits and its records."""
    from oc8.agent.control_tools import WEB_SEARCH_HITS_KEY
    from oc8.edition.tools import clean_parts

    context = context or {}
    listed = part_items(clean_parts(context.get("parts")))
    hits = _dicts(context.get(WEB_SEARCH_HITS_KEY))
    records = [{**one, "kind": KIND} for one in _dicts(context.get(RECORDS_KEY))]
    by_number: dict[int, dict[str, Any]] = {}
    for item in [*listed, *hits, *records]:
        n = item.get("n")
        if isinstance(n, int) and not isinstance(n, bool):
            by_number.setdefault(n, item)
    return list(by_number.values())


def part_items(parts: object) -> list[dict[str, Any]]:
    """The items of a message's `sources` parts."""
    return [
        item
        for part in _dicts(parts)
        if part.get("type") == "sources"
        for item in _dicts(part.get("items"))
    ]


def _dicts(raw: object) -> list[dict[str, Any]]:
    return [one for one in raw if isinstance(one, dict)] if isinstance(raw, list) else []


def cited_records(context: Mapping[str, Any] | None, answer: str) -> list[dict[str, Any]]:
    """The records `answer` cites, as chat sources (`ChatSourceDTO`), each with its
    entries and who read them: `chat.told.shown_parts` takes them off again."""
    cited = cited_numbers(answer)
    return [
        {
            "n": one["n"],
            "title": str(one.get("title") or ""),
            "url": str(one.get("url") or ""),
            "kind": KIND,
            "system": str(one.get("system") or ""),
            AREAS_KEY: one.get(AREAS_KEY),
            READ_BY_KEY: one.get(READ_BY_KEY),
        }
        for one in _dicts((context or {}).get(RECORDS_KEY))
        if one.get("n") in cited
    ]


How = Literal["place", "name", "drop"]


def in_words(
    text: str,
    items: Iterable[Mapping[str, Any]],
    how: How = "place",
    *,
    unseen: Iterable[Mapping[str, Any]] = (),
    defined: Collection[int] = (),
) -> str:
    """`text` with each number that cites one of `items` replaced. `place`: by the link
    under the system's name, or that name without one, as what the record is called stays
    readable for whoever may read the text later; `name`: by system and record; `drop`: by
    nothing, as each of `unseen`. Every other number stays, also those `defined` elsewhere
    in the same message."""
    said = {item["n"]: "" for item in unseen if isinstance(item.get("n"), int)}
    said |= {item["n"]: _said(item, how) for item in items if isinstance(item.get("n"), int)}
    out, end = "", 0
    for match in citations(text) if said else ():
        words = said.get(int(match[1]))
        if words is None or int(match[1]) in defined:
            continue
        out += text[end : match.start()]
        end = match.end()
        bare = out.rstrip(" \t")
        # The model may have written the link itself.
        link = words[words.find("](") + 1 :] if "](" in words else ""
        if not words or (link and bare.endswith(link)):
            out = bare
        else:
            out = f"{bare} ({words})" if bare and not bare.endswith("\n") else f"{out}({words})"
    return out + text[end:]


def _said(item: Mapping[str, Any], how: How) -> str:
    if how == "drop":
        return ""
    url = _address(item)
    title, system = _plain(item.get("title")), _plain(item.get("system"))
    if how == "place":
        title = system or _plain(urlsplit(url).hostname)
    if url and how == "place" and title:
        return f"[{title}]({f'<{url}>' if re.search(r'[()]', url) else url})"
    return ", ".join(dict.fromkeys(one for one in (system, title) if one))


def in_a_file(item: Mapping[str, Any]) -> str:
    """A source as a line of Markdown: system, name and address, which is a link only where
    it is one of the web."""
    said = [_plain(item.get("system")), _plain(item.get("title"))]
    url = re.sub(r"[\[\]()!`]", lambda one: f"%{ord(one[0]):02X}", _address(item))
    return ", ".join(one for one in (*said, f"<{url}>" if url else "") if one)


def _address(item: Mapping[str, Any]) -> str:
    """Of the web or none, and without what could end a link in Markdown."""
    return re.sub(r"[\s<>\\]", lambda one: quote(one[0]), safe_url(item.get("url")) or "")


def _plain(name: object) -> str:
    """A name of a system or a person, which can be no link and no markup."""
    return one_line(_MARKUP.sub(" ", str(name or "")), _NAME_CHARS)


# ------------------------------------------------------- for whoever reads it elsewhere


async def worded(db: AsyncSession, run: m.AgentRun | None, text: str, how: How = "place") -> str:
    """`text` with the numbers of the run in words for whoever it answers to, of the
    records they may see. Everybody else gets nothing in their place."""
    return (await _worder(db, run, how))(text) if cited_numbers(text) else text


async def without_sources(db: AsyncSession, run: m.AgentRun | None, text: str) -> str:
    """`text` for readers nobody can name: with nothing in the place of its numbers."""
    return await worded(db, run, text, "drop")


async def _worder(
    db: AsyncSession, run: m.AgentRun | None, how: How, defined: Collection[int] = ()
) -> Callable[[str], str]:
    items = await stored_sources(db, run.id) if run is not None else []
    told = [] if run is None or how == "drop" else await _may_be_told(db, run, items)
    return lambda text: in_words(text, told, how, unseen=items, defined=defined)


async def _may_be_told(
    db: AsyncSession, run: m.AgentRun, items: Sequence[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Those of `items` that whoever the run answers to may see: nobody outside and nobody
    unknown any, a member a record by its entries, as `chat.told.shown_parts` judges. What
    nobody asked for is read by whoever may see all the run read (`data_rights.results`)."""
    # Deferred: they reach modules that import this one.
    from oc8.data_rights.asker import resolve_asker
    from oc8.data_rights.results import seen_of_a_record

    marked = [one for one in items if one.get("kind") != KIND or _is_marked(one)]
    try:
        async with contained(db):
            asker = await resolve_asker(db, run)
            if asker.kind == "unidentified":
                return []
            if asker.kind == "automatic":
                return marked
            entries = frozenset(entry for one in marked for entry in entries_of(one))
            agent = await db.get(m.Agent, run.agent_id)
            seen = await seen_of_a_record(
                db, member_id=asker.member_id, entries=entries, agent=agent
            )
            return [one for one in marked if one.get("kind") != KIND or entries_of(one) <= seen]
    except Exception as exc:
        # By its class only: a message may quote the record.
        logger.warning("nobody is told of the sources of a run: %s", type(exc).__name__)
        return []


def _is_marked(item: Mapping[str, Any]) -> bool:
    return isinstance(item.get(AREAS_KEY), list)


#: Core tools whose texts go to somebody the run knows, and what a number in them becomes.
#: In those of every other it becomes nothing: colleagues read them, whose rights nobody
#: asks here.
_ELSEWHERE: Final[Mapping[str, How]] = {
    "ask_user": "name",
    "delegate_task": "place",
    "responsibility_close": "name",
    "responsibility_open": "name",
    "responsibility_update": "name",
    "schedule_followup": "name",
    "submit_result": "place",
}
#: Core tools that take a question or a command and leave no text for anybody.
_AS_WRITTEN: Final = frozenset(
    {
        "fetch_url",
        "find_tools",
        "read_chat_file",
        "read_context",
        "read_instruction_file",
        "read_reference_file",
        "read_resource",
        "read_run_file",
        "run_program",
        "run_shell",
        "search_chat_files",
        "search_knowledge",
        "search_memory",
        "web_search",
        "world_ask",
        "world_connect",
        "world_find",
        "world_look",
    }
)
#: Files that are read as they are written; in any other `[1]` may be a value.
_PROSE: Final = frozenset({"", ".htm", ".html", ".markdown", ".md", ".txt"})


async def sent_in_words(
    db: AsyncSession,
    run: m.AgentRun | None,
    tool: str,
    arguments: dict[str, Any],
    *,
    core: bool,
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The arguments of a call without the run's numbers, which stand for nothing outside
    the chat. All calls pass here before anything judges them, so what is approved is what
    is sent. Who reads what a system's tool writes nobody knows: they get neither the number
    nor what it stands for. `config`: its connection's."""
    texts = list(_texts(arguments))
    if not any(cited_numbers(text) for text in texts):
        return arguments
    if core:
        if tool in _AS_WRITTEN:
            return arguments
        how = _ELSEWHERE.get(tool, "drop")
        # Choices go to the messenger the person wrote from, a question alone does not.
        choices = tool == "ask_user" and arguments.get("questions")
        if choices and not await _asks_in_private(db, run):
            how = "drop"
    elif _only_reads(tool, config or {}):
        return arguments
    else:
        how = "drop"
    word = await _worder(db, run, how, defined_numbers(texts))
    if core and tool == "write_output_file":
        name, content = str(arguments.get("filename") or ""), arguments.get("content")
        if PurePath(name).suffix.lower() not in _PROSE or not isinstance(content, str):
            return arguments
        return {**arguments, "content": word(content)}
    changed: dict[str, Any] = _each_text(arguments, word)
    return changed


async def _asks_in_private(db: AsyncSession, run: m.AgentRun | None) -> bool:
    """Whether nobody but the person sees a question the run sends them."""
    from oc8.channels.registry import reaches_one_person

    channel = (run.context or {}).get("chat_channel") if run is not None else None
    return run is None or not channel or await reaches_one_person(db, run.tenant_id, str(channel))


def _texts(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        return [value]
    some = value.values() if isinstance(value, dict) else value
    return [text for one in some for text in _texts(one)] if isinstance(value, dict | list) else []


def _only_reads(tool: str, config: Mapping[str, Any]) -> bool:
    """As its capa says. What nobody classified may write."""
    from oc8.authz.pdp import required_right
    from oc8.capas.discovery import resolve_tool_pack_connection

    declared = resolve_tool_pack_connection(
        str(config.get("_plugin_name", "")), str(config.get("_connection_key", ""))
    )
    scopes = declared.scopes if declared is not None else None
    return required_right(tool, scopes if isinstance(scopes, dict) else None) == "read"


#: A list or an object written as a text.
_DATA: Final = re.compile(r"\s*[\[{(][\s\S]*[\]})]\s*")


def _each_text(value: Any, change: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        return value if _DATA.fullmatch(value) else change(value)
    if isinstance(value, dict):
        return {name: _each_text(one, change) for name, one in value.items()}
    if isinstance(value, list):
        return [_each_text(one, change) for one in value]
    return value


async def stored_sources(db: AsyncSession, run_id: uuid.UUID) -> list[dict[str, Any]]:
    """`run_sources` as stored now: another session may have run the tools."""
    from oc8.agent.control_tools import WEB_SEARCH_HITS_KEY

    keys = (RECORDS_KEY, WEB_SEARCH_HITS_KEY, "parts")
    row = await db.execute(
        select(*(m.AgentRun.context[key].label(key) for key in keys)).where(m.AgentRun.id == run_id)
    )
    found = row.mappings().one_or_none()
    return run_sources(dict(found)) if found is not None else []
