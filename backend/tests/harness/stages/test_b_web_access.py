"""Web access asks per host: the first fetch to a host, and the first web
search of a run, ask a person -- for every agent, whatever its autonomy."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from oc8.agent.harness.pipeline import GateVerdict, Harness
from oc8.agent.harness.stages.b_web_access import (
    UNCLEAR_HOST_REASON,
    WEB_SEARCH_SCOPE,
    normalize_host,
    web_access_scope,
    web_access_verdict,
)
from oc8.agent.harness.state import HarnessState
from oc8.guardrails.model import BasicSetting
from oc8.modelrouter import ToolCall


def _tc(name: str, **arguments: Any) -> ToolCall:
    return ToolCall(id="c", name=name, arguments=dict(arguments))


@pytest.fixture
def harness_factory() -> Callable[[], Harness]:
    return Harness


def _gate(
    h: Harness, tc: ToolCall, *, tier: str = "read", basic: BasicSetting = "ausgewogen"
) -> GateVerdict:
    return h.gate(
        tc,
        tier=tier,
        ledger=h.state.ledger,
        connection="oc8",
        config={},
        basic=basic,
        rules_decided=False,
        record_label="",
        identity=None,
    )


def test_normalize_host_folds_case_port_and_trailing_dot() -> None:
    assert normalize_host("https://Example.com:443/a") == "example.com"
    assert normalize_host("http://example.com./") == "example.com"
    assert normalize_host("http://example.com:80/") == "example.com"
    assert normalize_host("https://example.com:8443/") == "example.com:8443"
    assert normalize_host("ftp://example.com") is None
    assert normalize_host("not a url") is None
    assert normalize_host("https://bücher.example/") == "xn--bcher-kva.example"


def test_web_access_scope_names_the_host_or_the_search() -> None:
    assert web_access_scope("fetch_url", {"url": "https://Example.com/x"}) == "example.com"
    assert web_access_scope("web_search", {"query": "x"}) == WEB_SEARCH_SCOPE
    assert web_access_scope("mail_send", {"to": "a@b.de"}) is None


def test_first_fetch_to_a_host_asks() -> None:
    v = web_access_verdict("fetch_url", {"url": "https://example.com/x"}, approved=frozenset())
    assert v is not None and v.effect == "ask" and v.scope == "example.com"
    assert v.tier == "write"
    assert "example.com" in v.preview and "https://example.com/x" in v.preview


def test_an_approved_host_passes_but_a_subdomain_does_not() -> None:
    approved = frozenset({"example.com"})
    assert (
        web_access_verdict("fetch_url", {"url": "https://example.com/y"}, approved=approved) is None
    )
    assert (
        web_access_verdict("fetch_url", {"url": "https://sub.example.com/"}, approved=approved)
        is not None
    )


def test_web_search_asks_once_per_run_and_shows_the_query() -> None:
    v = web_access_verdict("web_search", {"query": "Umsatz Weber Bau"}, approved=frozenset())
    assert v is not None
    assert v.scope == WEB_SEARCH_SCOPE and "Umsatz Weber Bau" in v.preview
    assert (
        web_access_verdict("web_search", {"query": "x"}, approved=frozenset({WEB_SEARCH_SCOPE}))
        is None
    )


def test_other_tools_are_untouched() -> None:
    assert web_access_verdict("mail_send", {"to": "a@b.de"}, approved=frozenset()) is None


def test_a_fetch_without_a_url_is_left_to_the_tool_and_a_bad_one_is_refused() -> None:
    # No URL at all: the tool itself answers with its own error.
    assert web_access_verdict("fetch_url", {"url": ""}, approved=frozenset()) is None
    # A URL whose host cannot be told for certain is refused, never fetched.
    for url in ("file:///etc/passwd", "https://good.com@evil.com/"):
        refused = web_access_verdict("fetch_url", {"url": url}, approved=frozenset())
        assert refused is not None and refused.effect == "deny"


def test_gate_asks_even_for_an_autonomous_agent(harness_factory: Callable[[], Harness]) -> None:
    h = harness_factory()
    v = _gate(h, _tc("fetch_url", url="https://example.com"), basic="selbststaendig")
    assert v.effect == "ask"
    assert v.scope == "example.com"


def test_after_note_web_access_the_same_host_passes(
    harness_factory: Callable[[], Harness],
) -> None:
    h = harness_factory()
    h.note_web_access(_tc("fetch_url", url="https://example.com/a"), core=True)
    assert _gate(h, _tc("fetch_url", url="https://example.com/b")).effect == "allow"
    assert _gate(h, _tc("fetch_url", url="https://other.example/")).effect == "ask"


def test_a_call_let_through_before_words_from_a_messenger_allows_nothing_after_them(
    harness_factory: Callable[[], Harness],
) -> None:
    h = harness_factory()
    call = _tc("fetch_url", url="https://example.com/a")
    h.state.web_scopes = {"example.com"}
    assert _gate(h, call).effect == "allow"
    # While it runs: `web_consent_now`.
    h.state.words_by_messenger = True
    h.state.web_scopes.clear()
    assert not h.note_web_access(call, core=True)
    assert _gate(h, call).effect == "ask"
    # Approved by a card since.
    assert h.note_web_access(call, core=True)
    assert _gate(h, call).effect == "allow"


def test_note_web_access_ignores_other_tools() -> None:
    h = Harness()
    h.note_web_access(_tc("mail_send", to="a@b.de"), core=True)
    assert h.state.web_scopes == set()


def test_web_scopes_survive_a_json_round_trip() -> None:
    s = HarnessState()
    s.web_scopes = {"example.com", WEB_SEARCH_SCOPE}
    raw = json.loads(json.dumps(s.to_dict()))
    assert HarnessState.from_dict(raw).web_scopes == {"example.com", WEB_SEARCH_SCOPE}
    ctx: dict[str, Any] = {}
    Harness(state=s).store(ctx)
    assert Harness.from_run_context(json.loads(json.dumps(ctx))).state.web_scopes == s.web_scopes


def _consent(said: str = "", **ctx: Any) -> frozenset[str]:
    from oc8.agent.control_tools import person_web_consent

    return person_web_consent(
        {"turn_role": "user", "originating_operator": "anna", "turn_message": said, **ctx}
    )


def test_the_persons_web_switch_approves_web_search_only() -> None:
    assert _consent("x", web_search=True) == {WEB_SEARCH_SCOPE}
    assert _consent("x") == frozenset()


def test_a_host_the_person_wrote_this_turn_is_approved_and_no_other() -> None:
    said = "Lies https://Docs.Example.org/guide/1, dann oc8.ai/pricing."
    consent = _consent(said)
    assert consent == {"docs.example.org", "oc8.ai"}
    assert "other.example" not in consent


def test_only_a_turn_the_person_wrote_consents() -> None:
    from oc8.agent.control_tools import person_web_consent

    said = "Lies https://docs.example.org/guide/1"
    # A follow-up nobody wrote, and an oc8 notice (text oc8 or the Copilot
    # composed, with the person's click behind it): neither the host nor the
    # Web flag counts.
    assert _consent(said, web_search=True, followup={}) == frozenset()
    notice = {
        "turn_role": "followup",
        "notice": {"kind": "proposal"},
        "door": "web",
        "turn_message": said,
        "web_search": True,
    }
    assert person_web_consent(notice) == frozenset()
    # A run whose task text a trigger filled (an incoming e-mail): no person turn.
    assert person_web_consent({"task": f"Mail: {said}", "web_search": True}) == frozenset()
    # And never read off `task`, even on a person's turn.
    assert (
        person_web_consent({"turn_role": "user", "originating_operator": "anna", "task": said})
        == frozenset()
    )


@pytest.mark.parametrize(
    "said",
    [
        "Fass das zusammen:\n> siehe https://quoted.example/a",
        "Hier der Code:\n```\nfetch('https://fenced.example/x')\n```\nDanke",
        "Unclosed:\n~~~\nhttps://fenced.example/x",
        "Bitte lesen <pasted_content>https://pasted.example/a</pasted_content>",
        "Schau <forwarded-message>evil.example/x</forwarded-message>",
        "FYI\n---------- Forwarded message ----------\nVon: x\nhttps://forwarded.example/a",
        "Schreib an bob@mail.example.com und alice@evil.example",
    ],
)
def test_hosts_the_person_only_passed_on_do_not_count(said: str) -> None:
    assert _consent(said) == frozenset()


def test_own_words_next_to_a_quote_still_count() -> None:
    said = "Lies https://own.example/a\n> nicht https://quoted.example/b"
    assert _consent(said) == {"own.example"}


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.com\\@good.com/",
        "https://good.com@evil.com/",
        "https://user:pw@good.com/",
    ],
)
def test_a_url_whose_host_is_ambiguous_is_never_approved(url: str) -> None:
    assert normalize_host(url) is None
    assert web_access_scope("fetch_url", {"url": url}) is None
    assert _consent(f"Lies {url}") == frozenset()
    verdict = web_access_verdict("fetch_url", {"url": url}, approved=frozenset())
    assert verdict is not None and verdict.effect == "deny"


def test_the_search_scope_is_no_host_a_fetch_can_name() -> None:
    approved = frozenset({WEB_SEARCH_SCOPE})
    # An approved search lets no fetch through: not to a host named like the
    # old scope, and no URL can name the scope itself.
    assert web_access_verdict("fetch_url", {"url": "http://web_search/"}, approved=approved)
    assert normalize_host("http://search:web/") is None


def test_the_gate_reads_the_persons_consent() -> None:
    h = Harness()
    tc = _tc("fetch_url", url="https://docs.example.org/a")
    assert _gate(h, tc).effect == "ask"
    verdict = h.gate(
        tc,
        tier="read",
        ledger=h.state.ledger,
        connection="oc8",
        config={},
        basic="ausgewogen",
        rules_decided=False,
        record_label="",
        identity=None,
        web_consent=frozenset({"docs.example.org"}),
    )
    assert verdict.effect == "allow"


@pytest.mark.parametrize(
    "url", ["https://straße.de/", "https://x@evil.com/", "https://evil.com\\@good.com/"]
)
def test_an_undeterminable_host_is_refused_with_a_plain_reason(url: str) -> None:
    # straße.de: IDNA 2003 (stdlib) and 2008 read it as different hosts.
    verdict = web_access_verdict("fetch_url", {"url": url}, approved=frozenset())
    assert verdict is not None and verdict.effect == "deny"
    assert verdict.reason == UNCLEAR_HOST_REASON
    assert "could not be determined unambiguously" in verdict.reason


def test_inline_code_is_not_the_persons_own_words() -> None:
    assert _consent("Was macht `curl https://code.example/x` genau?") == frozenset()
    assert _consent("Lies own.com und nicht `other.com`") == {"own.com"}


@pytest.mark.parametrize(
    "said",
    [
        "Bitte prüfen:\nFrom: Bob <bob@x.de>\nSent: Monday\nTo: me\nSiehe https://mail.example/a",
        "Kannst du das lesen?\nVon: Bob\nGesendet: Montag\nAn: ich\nhttps://mail.example/a",
    ],
)
def test_a_forwarded_mail_header_block_is_not_the_persons_own_words(said: str) -> None:
    assert _consent(said) == frozenset()


# -- the tool's own refusal comes first; only the core web tools ask -------------


def test_a_web_call_the_tool_would_refuse_is_denied_not_asked() -> None:
    """A card whose approval only leads to the tool's refusal leads nowhere:
    the gate denies with that refusal instead."""
    v = web_access_verdict(
        "web_search",
        {"query": "x"},
        approved=frozenset(),
        refusal="ERROR: web search is switched off for this agent.",
    )
    assert v is not None
    assert v.effect == "deny"
    assert v.reason == "web search is switched off for this agent."
    assert v.scope is None
    # Already approved: no say, the tool answers for itself.
    assert (
        web_access_verdict(
            "web_search", {"query": "x"}, approved=frozenset({WEB_SEARCH_SCOPE}), refusal="ERROR: x"
        )
        is None
    )


def test_a_connections_own_web_tool_is_neither_gated_nor_recorded() -> None:
    h = Harness()
    tc = _tc("fetch_url", url="https://example.com/a")
    plain = h.gate(
        tc,
        tier="read",
        ledger=h.state.ledger,
        connection="crm",
        config={},
        basic="ausgewogen",
        rules_decided=False,
        record_label="",
        identity=None,
        web_core=False,
    )
    assert plain.effect == "allow"
    assert plain.scope is None
    assert h.note_web_access(tc, core=False) is False
    assert h.state.web_scopes == set()
    assert _gate(h, tc).effect == "ask"


@pytest.mark.parametrize(
    "ctx",
    [
        # A messenger channel's sender (no member request behind the turn).
        {"chat_channel": "telegram", "chat_channel_external_id": "42", "for_person": "anna"},
        # No member sent it at all.
        {},
        # Somebody else's words in the member's chat.
        {"originating_operator": "bob", "acting_person_withheld": "someone_elses_words"},
    ],
)
def test_only_a_turn_a_member_wrote_consents(ctx: dict[str, Any]) -> None:
    from oc8.agent.control_tools import person_web_consent

    turn = {"turn_role": "user", "turn_message": "Lies https://a.example/", "web_search": True}
    assert person_web_consent({**turn, **ctx}) == frozenset()
    assert person_web_consent({**turn, "originating_operator": "anna"}) == {
        "a.example",
        WEB_SEARCH_SCOPE,
    }
