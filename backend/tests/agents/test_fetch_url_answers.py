"""fetch_url for answers (spec §11.3): a page comes back as its text, under the
spill threshold, so the model sees the body rather than the `<head>`; a search
engine's result page is refused; the Copilot's chat turn fetches at most
MAX_FETCHES_PER_CHAT_TURN pages, and is offered the tool only when the Web
switch is on or a URL was named. Agents are unaffected by the last two."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.agent.control_tools import (
    FETCH_URL,
    MAX_FETCHES_PER_CHAT_TURN,
    execute_control_tool,
    fetch_url_offered,
    offered_tools,
    web_call_refusal,
)
from oc8.agent.harness.stages.c_spill import SPILL_THRESHOLD_CHARS
from oc8.authz.pdp import Decision, Effect
from oc8.modelrouter import ToolCall

_PAGE = (
    "<html><head><title>Pricing</title><style>body{color:red}</style>"
    "<script>var tracking = 1;</script></head><body><nav>Home</nav>"
    "<main><h1>Free plan</h1><p>Includes 3 agents and 1 million tokens.</p></main>"
    + ("<p>filler paragraph</p>" * 3000)
    + "</body></html>"
)


async def _seed(
    db: Any, tenant: uuid.UUID, *, assistant: bool, source: str = "chat", **ctx: Any
) -> tuple[m.Agent, m.Task, m.AgentRun]:
    dept = m.Department(tenant_id=tenant, name="Ops", frame={})
    db.add(dept)
    await db.flush()
    agent = m.Agent(
        tenant_id=tenant,
        department_id=dept.id,
        name="Copilot" if assistant else "Writer",
        is_tenant_assistant=assistant,
        definition={},
        presentation={},
        narrowing={},
    )
    db.add(agent)
    await db.flush()
    task = m.Task(tenant_id=tenant, department_id=dept.id, title="t", state="in_progress")
    db.add(task)
    run = m.AgentRun(
        tenant_id=tenant,
        agent_id=agent.id,
        source=source,
        state="running",
        context={"task": "Alice: read https://oc8.example/pricing", **ctx},
    )
    db.add(run)
    await db.flush()
    return agent, task, run


async def _fetch(db: Any, agent: m.Agent, task: m.Task, run: m.AgentRun, url: str) -> str:
    outcome = await execute_control_tool(
        db,
        tenant_id=agent.tenant_id,
        agent=agent,
        task=task,
        tc=ToolCall(id="c", name="fetch_url", arguments={"url": url}),
        decision=Decision(Effect.ALLOW),
        assigned_skills=[],
        active_skills=[],
        mcp_conn=None,
        originating_operator=None,
        run_id=run.id,
    )
    assert outcome is not None
    return outcome.output


@pytest.fixture
def fetched(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    async def fake_safe_fetch(url: str, **_: Any) -> tuple[str, str]:
        seen.append(url)
        return _PAGE, "text/html"

    monkeypatch.setattr("oc8.knowledge.connectors.fetcher.safe_fetch", fake_safe_fetch)
    return seen


@pytest.mark.asyncio
async def test_a_page_comes_back_as_text_under_the_spill_threshold(
    app_session: Any, fetched: list[str]
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run = await _seed(db, tenant, assistant=False)
        out = await _fetch(db, agent, task, run, "https://oc8.example/pricing")
    assert "Includes 3 agents and 1 million tokens." in out
    assert "<p>" not in out and "tracking" not in out and "color:red" not in out
    # The step stamp goes in front; the whole result still is not spilled.
    assert len(out) < SPILL_THRESHOLD_CHARS - 200
    assert "[truncated" in out


@pytest.mark.parametrize(
    ("tool", "arguments", "refused"),
    [
        ("fetch_url", {"url": "https://oc8.example/a"}, False),
        ("fetch_url", {"url": "https://oc8.example/a", "Address": "https://b.example"}, True),
        ("web_search", {"query": "oc8", "max_results": 3}, False),
        ("web_search", {"query": "oc8", "url": "https://oc8.example/a"}, True),
    ],
)
def test_words_a_web_tool_does_not_know_are_refused_before_anybody_is_asked(
    tool: str, arguments: dict[str, Any], refused: bool
) -> None:
    """They would stand on the card of the request and do nothing."""
    agent = m.Agent(tenant_id=uuid.uuid4(), name="Nora", definition={})
    said = web_call_refusal(agent, tool, arguments, source="chat", context={}, definition={})
    assert ("takes only" in (said or "")) is refused


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "https://www.google.com/search?q=oc8+free+plan",
        "https://www.google.de/search?q=oc8",
        "https://www.bing.com/search?q=oc8",
        "https://duckduckgo.com/?q=oc8",
        "https://html.duckduckgo.com/html/?q=oc8",
        "https://search.yahoo.com/search?p=oc8",
        "https://www.ecosia.org/search?q=oc8",
        "https://www.startpage.com/do/search?q=oc8",
        "https://search.brave.com/search?q=oc8",
    ],
)
async def test_a_search_engine_result_page_is_refused(
    app_session: Any, fetched: list[str], url: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run = await _seed(db, tenant, assistant=False)
        out = await _fetch(db, agent, task, run, url)
    assert out.startswith("ERROR") and "web_search" in out and "Web" in out
    assert fetched == []


@pytest.mark.asyncio
async def test_a_non_search_page_on_a_search_engines_domain_is_read(
    app_session: Any, fetched: list[str]
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run = await _seed(db, tenant, assistant=False)
        out = await _fetch(db, agent, task, run, "https://developers.google.com/docs/api")
    assert not out.startswith("ERROR")


@pytest.mark.asyncio
async def test_the_copilots_chat_turn_fetches_at_most_five_pages(
    app_session: Any, fetched: list[str]
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run = await _seed(db, tenant, assistant=True)
        outs = [
            await _fetch(db, agent, task, run, f"https://oc8.example/p{n}")
            for n in range(MAX_FETCHES_PER_CHAT_TURN + 1)
        ]
    assert MAX_FETCHES_PER_CHAT_TURN == 5
    assert all(not o.startswith("ERROR") for o in outs[:-1])
    assert outs[-1].startswith("ERROR") and "5 pages" in outs[-1]
    assert len(fetched) == MAX_FETCHES_PER_CHAT_TURN


@pytest.mark.asyncio
async def test_an_agent_has_no_fetch_cap(app_session: Any, fetched: list[str]) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run = await _seed(db, tenant, assistant=False)
        outs = [
            await _fetch(db, agent, task, run, f"https://oc8.example/p{n}")
            for n in range(MAX_FETCHES_PER_CHAT_TURN + 1)
        ]
    assert all(not o.startswith("ERROR") for o in outs)


@pytest.mark.asyncio
async def test_the_copilot_is_refused_a_fetch_its_turn_never_offered(
    app_session: Any, fetched: list[str]
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run = await _seed(
            db, tenant, assistant=True, task="Alice: Was ist im Free Plan enthalten?"
        )
        out = await _fetch(db, agent, task, run, "https://oc8.example/pricing")
    assert out.startswith("ERROR") and "not offered" in out
    assert fetched == []


def _assistant() -> m.Agent:
    return m.Agent(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        department_id=uuid.uuid4(),
        name="Copilot",
        is_tenant_assistant=True,
        definition={},
    )


def test_the_copilot_is_offered_fetch_url_only_when_the_turn_calls_for_it() -> None:
    copilot = _assistant()
    plain = {"task": "Alice: Was ist im Free Plan enthalten?"}
    assert not fetch_url_offered(copilot, source="chat", context=plain)
    # The Web switch.
    assert fetch_url_offered(copilot, source="chat", context={**plain, "web_search": True})
    # A URL in the person's turn or in an active skill -- not a pinned
    # record's own data (review M5).
    assert fetch_url_offered(
        copilot, source="chat", context={"task": "Alice: summarise https://x.example/a"}
    )
    assert not fetch_url_offered(
        copilot,
        source="chat",
        context={**plain, "context_manifest": [{"title": "Spec", "url": "https://x.example"}]},
    )
    assert fetch_url_offered(
        copilot, source="chat", context=plain, skill_texts=["Check http://status.example daily"]
    )
    # Not a chat turn, or not the Copilot: as before.
    assert fetch_url_offered(copilot, source="delegation", context=plain)
    writer = m.Agent(tenant_id=uuid.uuid4(), department_id=uuid.uuid4(), name="Writer")
    assert fetch_url_offered(writer, source="chat", context=plain)


def test_offered_tools_withholds_fetch_url_when_told() -> None:
    copilot = _assistant()

    def names(**kw: Any) -> set[str]:
        return {
            t.name
            for t in offered_tools(
                copilot, assigned_skills=[], active_skills=[], mcp_tools=[], **kw
            )
        }

    assert FETCH_URL.name in names()
    assert FETCH_URL.name not in names(offer_fetch_url=False)


def test_the_description_says_not_to_search_with_it() -> None:
    text = FETCH_URL.description
    assert "never to search" in text
    assert "web_search" in text


class _Answers:
    def __init__(self) -> None:
        self.tools: list[set[str]] = []

    def __call__(self, *args: Any, **kw: Any) -> Any:
        from oc8.modelrouter import CompletionResult, Usage, chunk_from_result

        self.tools.append({t.name for t in kw.get("tools") or []})

        async def _gen() -> Any:
            yield chunk_from_result(
                CompletionResult(
                    text="An answer.",
                    tool_calls=[],
                    usage=Usage(tokens_in=1, tokens_out=1),
                    stop_reason="stop",
                    provider="fake",
                    model="fake",
                )
            )

        return _gen()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ctx", "offered"),
    [
        ({"task": "Alice: Was ist im Free Plan enthalten?"}, False),
        ({"task": "Alice: Was ist im Free Plan enthalten?", "web_search": True}, True),
        ({"task": "Alice: summarise https://oc8.example/pricing"}, True),
    ],
)
async def test_the_engine_offers_the_copilot_fetch_url_only_when_called_for(
    app_session: Any, monkeypatch: pytest.MonkeyPatch, ctx: dict[str, Any], offered: bool
) -> None:
    from oc8.agent.engine import run_agent

    stream = _Answers()
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", stream)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _task, run = await _seed(db, tenant, assistant=True, **ctx)
        await run_agent(db, agent=agent, task_text=ctx["task"], tenant_id=tenant, run_id=run.id)
    assert (FETCH_URL.name in stream.tools[0]) is offered


@pytest.mark.parametrize(
    ("url", "search"),
    [
        ("https://www.google.com/search?q=oc8", True),
        ("https://google.co.uk/webhp?q=oc8", True),
        ("https://www.google.com/search", False),
        ("https://developers.google.com/search/docs/fundamentals", False),
        ("https://support.google.com/search?q=x", False),
        ("https://duckduckgo.com/?q=oc8", True),
        ("https://html.duckduckgo.com/html/?q=oc8", True),
        ("https://lite.duckduckgo.com/lite?q=oc8", True),
        ("https://duckduckgo.com/duckduckgo-help-pages/", False),
        ("https://www.bing.com/?q=oc8", True),
        ("https://www.bing.com/search?q=oc8", True),
        ("https://www.bing.com/maps", False),
        ("https://yandex.ru/search/?text=oc8", True),
        ("https://kagi.com/search?q=oc8", True),
        ("https://kagi.com/pricing", False),
        ("https://search.brave.com/search?q=oc8", True),
        ("https://brave.com/search/", False),
        ("https://www.startpage.com/do/search?q=oc8", True),
        ("https://oc8.example/search?q=pricing", False),
        ("https://www.google.com/Search/?q=oc8", True),
        ("https://WWW.Bing.com/SEARCH?q=oc8", True),
        ("https://kagi.com/search/?q=oc8", True),
        ("https://news.google.com/search?q=oc8", True),
        ("https://news.google.de/search?q=oc8", True),
        ("https://scholar.google.com/scholar?q=agents", True),
        ("https://news.google.com/topics/abc", False),
        ("https://scholar.google.com/citations?user=x", False),
    ],
)
def test_search_pages_are_told_apart_from_pages_on_their_domains(url: str, search: bool) -> None:
    from oc8.agent.control_tools import is_search_page

    assert is_search_page(url) is search


@pytest.mark.asyncio
async def test_a_redirect_to_a_search_page_is_refused(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    from oc8.knowledge.connectors import fetcher

    hops: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hops.append(str(request.url))
        return httpx.Response(302, headers={"location": "https://www.google.com/search?q=oc8"})

    real_client = httpx.AsyncClient

    def client(*args: Any, **kw: Any) -> httpx.AsyncClient:
        kw.pop("transport", None)
        return real_client(*args, transport=httpx.MockTransport(handler), **kw)

    monkeypatch.setattr(fetcher.httpx, "AsyncClient", client)
    monkeypatch.setattr(fetcher, "_guard", lambda _url: None)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run = await _seed(db, tenant, assistant=False)
        out = await _fetch(db, agent, task, run, "https://oc8.example/go")
    assert out.startswith("ERROR") and "web_search" in out
    assert hops == ["https://oc8.example/go"]


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["https://x@evil.com/", "https://evil.com\\@good.com/"])
async def test_fetch_url_never_fetches_a_url_whose_host_is_unclear(
    app_session: Any, fetched: list[str], url: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run = await _seed(db, tenant, assistant=False)
        out = await _fetch(db, agent, task, run, url)
    assert out.startswith("ERROR") and "could not be determined unambiguously" in out
    assert fetched == []


@pytest.mark.asyncio
async def test_fetch_url_refuses_a_redirect_to_an_unapproved_host(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    from oc8.agent.harness.state import HarnessState
    from oc8.knowledge.connectors import fetcher

    hops: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hops.append(str(request.url))
        if request.url.host == "a.example" and request.url.path == "/go":
            return httpx.Response(302, headers={"location": "https://a.example/next"})
        if request.url.host == "a.example":
            return httpx.Response(302, headers={"location": "https://b.example/page"})
        return httpx.Response(
            200,
            headers={"content-type": "text/plain"},
            stream=httpx.ByteStream(b"should never be fetched"),
        )

    real_client = httpx.AsyncClient

    def client(*args: Any, **kw: Any) -> httpx.AsyncClient:
        kw.pop("transport", None)
        return real_client(*args, transport=httpx.MockTransport(handler), **kw)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    monkeypatch.setattr(fetcher, "_guard", lambda _url: None)
    state = HarnessState()
    state.web_scopes = {"a.example"}
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run = await _seed(db, tenant, assistant=False)
        outcome = await execute_control_tool(
            db,
            tenant_id=agent.tenant_id,
            agent=agent,
            task=task,
            tc=ToolCall(id="c", name="fetch_url", arguments={"url": "https://a.example/go"}),
            decision=Decision(Effect.ALLOW),
            assigned_skills=[],
            active_skills=[],
            mcp_conn=None,
            originating_operator=None,
            run_id=run.id,
            harness_state=state,
        )
    assert outcome is not None
    assert outcome.output.startswith("ERROR") and "b.example" in outcome.output
    # A same-host hop is followed; the hop to the unapproved host never is.
    assert hops == ["https://a.example/go", "https://a.example/next"]


@pytest.mark.asyncio
async def test_the_run_row_is_not_locked_while_the_page_loads(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fetch can take 10 s; the run's row (its Stop, its steering) must
    stay free meanwhile. The count is taken after the page answered."""
    from sqlalchemy import text

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run = await _seed(db, tenant, assistant=True)
    free_during_fetch: list[bool] = []

    async def fake_safe_fetch(url: str, **_: Any) -> tuple[str, str]:
        async with app_session(tenant) as other:
            try:
                await other.execute(
                    text("SELECT id FROM agent_run WHERE id = :id FOR UPDATE NOWAIT"),
                    {"id": run.id},
                )
                free_during_fetch.append(True)
            except Exception:
                free_during_fetch.append(False)
                raise
        return _PAGE, "text/html"

    monkeypatch.setattr("oc8.knowledge.connectors.fetcher.safe_fetch", fake_safe_fetch)
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run.id)
        out = await _fetch(db, agent, task, run, "https://oc8.example/pricing")
        await db.refresh(run)
        assert run.context.get("url_fetches") == 1
    assert free_during_fetch == [True]
    assert not out.startswith("ERROR")


@pytest.mark.parametrize(
    ("message", "offered"),
    [
        ("lies oc8.ai/pricing", True),
        ("Was steht auf docs.oc8.ai?", True),
        ("check www.example.com please", True),
        ("open report.pdf and config.py", False),
        ("z.B. die Preise", False),
        ("Was ist im Free Plan enthalten?", False),
    ],
)
def test_a_bare_domain_the_person_wrote_counts_as_named(message: str, offered: bool) -> None:
    ctx = {"turn_message": message, "task": f"Alice: {message}"}
    assert fetch_url_offered(_assistant(), source="chat", context=ctx) is offered


def test_only_what_the_person_wrote_this_turn_counts() -> None:
    # The isolated runtime overwrites `task` with the flattened transcript:
    # a URL from an earlier turn, or from oc8's own pinned-record data, does
    # not open the web for this one.
    ctx = {
        "turn_message": "Was ist im Free Plan enthalten?",
        "task": "Bob: see https://old.example/x\nAlice: Was ist im Free Plan enthalten?",
        "context_manifest": [{"kind": "run", "label": "r", "url": "https://oc8.local/runs/1"}],
    }
    assert not fetch_url_offered(_assistant(), source="chat", context=ctx)


def test_the_turn_keeps_what_the_person_wrote() -> None:
    from oc8.chat.turn_context import turn_keys

    keys = turn_keys(
        turn_role="user", message="lies oc8.ai/pricing", turn_text="lies oc8.ai/pricing\n\n[mode]",
        transcript_until=None,
    )  # fmt: skip
    assert keys["turn_message"] == "lies oc8.ai/pricing"


@pytest.mark.asyncio
async def test_the_fifth_fetch_passes_and_the_sixth_never_leaves(
    app_session: Any, fetched: list[str]
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run = await _seed(db, tenant, assistant=True, url_fetches=4)
        fifth = await _fetch(db, agent, task, run, "https://oc8.example/5")
        sixth = await _fetch(db, agent, task, run, "https://oc8.example/6")
    assert not fifth.startswith("ERROR")
    assert sixth.startswith("ERROR") and "5 pages" in sixth
    # The refused call made no outbound request.
    assert fetched == ["https://oc8.example/5"]


async def _redirected(
    app_session: Any,
    monkeypatch: pytest.MonkeyPatch,
    *,
    url: str,
    to: str,
    approved: set[str],
    phone_words: bool = False,
    **ctx: Any,
) -> tuple[str, list[str]]:
    """`url` redirects to `to`, which answers: (the tool's output, the hops
    requested). `phone_words`: some went into the turn meanwhile."""
    import httpx

    from oc8.agent.harness.state import HarnessState
    from oc8.knowledge.connectors import fetcher

    hops: list[str] = []
    start = httpx.URL(url)

    def handler(request: httpx.Request) -> httpx.Response:
        hops.append(str(request.url))
        if request.url.host == start.host and request.url.path == start.path:
            return httpx.Response(302, headers={"location": to})
        return httpx.Response(
            200, headers={"content-type": "text/plain"}, stream=httpx.ByteStream(b"the page")
        )

    real_client = httpx.AsyncClient

    def client(*args: Any, **kw: Any) -> httpx.AsyncClient:
        kw.pop("transport", None)
        return real_client(*args, transport=httpx.MockTransport(handler), **kw)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    monkeypatch.setattr(fetcher, "_guard", lambda _url: None)
    state = HarnessState()
    state.web_scopes = set(approved)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, task, run = await _seed(db, tenant, assistant=False, **ctx)
        if phone_words:
            db.add(
                m.RunInput(
                    tenant_id=tenant,
                    run_id=run.id,
                    author_member_id=uuid.uuid4(),
                    text="und das",
                    delivery="steer",
                    from_messenger=True,
                )
            )
            await db.flush()
        outcome = await execute_control_tool(
            db,
            tenant_id=agent.tenant_id,
            agent=agent,
            task=task,
            tc=ToolCall(id="c", name="fetch_url", arguments={"url": url}),
            decision=Decision(Effect.ALLOW),
            assigned_skills=[],
            active_skills=[],
            mcp_conn=None,
            originating_operator=None,
            run_id=run.id,
            harness_state=state,
        )
    assert outcome is not None
    return outcome.output, hops


@pytest.mark.asyncio
async def test_a_redirect_to_a_host_the_person_named_this_turn_is_followed(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The person named b.example on their own turn: a hop there is theirs
    to reach as much as a direct call (`person_web_consent`)."""
    out, hops = await _redirected(
        app_session,
        monkeypatch,
        url="https://a.example/go",
        to="https://b.example/page",
        approved={"a.example"},
        turn_role="user",
        originating_operator="anna",
        turn_message="Vergleich a.example mit https://b.example/page",
    )
    assert out == "[text/plain] the page"
    assert hops == ["https://a.example/go", "https://b.example/page"]


@pytest.mark.asyncio
async def test_a_redirect_to_a_named_host_is_refused_once_words_come_from_a_phone(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, hops = await _redirected(
        app_session,
        monkeypatch,
        url="https://a.example/go",
        to="https://b.example/page",
        approved={"a.example"},
        phone_words=True,
        turn_role="user",
        originating_operator="anna",
        turn_message="Vergleich a.example mit https://b.example/page",
    )
    assert out.startswith("ERROR") and "b.example" in out
    assert hops == ["https://a.example/go"]


@pytest.mark.asyncio
async def test_a_redirect_to_a_host_only_named_in_a_quote_is_refused(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, hops = await _redirected(
        app_session,
        monkeypatch,
        url="https://a.example/go",
        to="https://b.example/page",
        approved={"a.example"},
        turn_role="user",
        originating_operator="anna",
        turn_message="Lies a.example\n> siehe https://b.example/page",
    )
    assert out.startswith("ERROR") and "b.example" in out
    assert hops == ["https://a.example/go"]


@pytest.mark.parametrize(
    ("url", "to"),
    [
        ("https://example.com/go", "https://www.example.com/page"),
        ("https://www.example.com/go", "https://example.com/page"),
    ],
)
@pytest.mark.asyncio
async def test_a_redirect_between_a_host_and_its_www_twin_stays_approved(
    app_session: Any, monkeypatch: pytest.MonkeyPatch, url: str, to: str
) -> None:
    """Decided: `example.com` <-> `www.example.com` is the same site for a
    redirect hop, under the one approval."""
    from oc8.agent.harness.stages.b_web_access import normalize_host

    out, hops = await _redirected(
        app_session, monkeypatch, url=url, to=to, approved={normalize_host(url) or ""}
    )
    assert out == "[text/plain] the page"
    assert hops == [url, to]


@pytest.mark.parametrize(
    "to",
    ["https://www2.example.com/page", "https://www.other.com/page", "https://sub.example.com/x"],
)
@pytest.mark.asyncio
async def test_only_the_www_twin_is_the_same_host(
    app_session: Any, monkeypatch: pytest.MonkeyPatch, to: str
) -> None:
    out, hops = await _redirected(
        app_session, monkeypatch, url="https://example.com/go", to=to, approved={"example.com"}
    )
    assert out.startswith("ERROR")
    assert hops == ["https://example.com/go"]
