"""Web access asks per host: the first fetch to a host, and the first web
search of a run, ask a person -- for every agent, whatever its autonomy."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from oc8.agent.harness.pipeline import GateVerdict, Harness
from oc8.agent.harness.stages.b_web_access import (
    WEB_SEARCH_SCOPE,
    normalize_host,
    web_access_scope,
    web_access_verdict,
)
from oc8.agent.harness.state import HarnessState
from oc8.modelrouter import ToolCall


def _tc(name: str, **arguments: Any) -> ToolCall:
    return ToolCall(id="c", name=name, arguments=dict(arguments))


@pytest.fixture
def harness_factory() -> Callable[[], Harness]:
    return Harness


def _gate(
    h: Harness, tc: ToolCall, *, tier: str = "read", autonomy: str = "default"
) -> GateVerdict:
    return h.gate(
        tc,
        tier=tier,
        ledger=h.state.ledger,
        connection="oc8",
        config={},
        autonomy=autonomy,
        granted=False,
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
    assert v.scope == "web_search" and "Umsatz Weber Bau" in v.preview
    assert (
        web_access_verdict("web_search", {"query": "x"}, approved=frozenset({"web_search"})) is None
    )


def test_other_tools_are_untouched() -> None:
    assert web_access_verdict("mail_send", {"to": "a@b.de"}, approved=frozenset()) is None


def test_a_fetch_without_a_usable_url_is_left_to_the_tool() -> None:
    # No host to ask about: the tool itself answers with its own error.
    assert web_access_verdict("fetch_url", {"url": ""}, approved=frozenset()) is None
    assert (
        web_access_verdict("fetch_url", {"url": "file:///etc/passwd"}, approved=frozenset()) is None
    )


def test_gate_asks_even_for_an_autonomous_agent(harness_factory: Callable[[], Harness]) -> None:
    h = harness_factory()
    v = _gate(h, _tc("fetch_url", url="https://example.com"), autonomy="autonomous")
    assert v.effect == "ask"
    assert v.scope == "example.com"


def test_after_note_web_access_the_same_host_passes(
    harness_factory: Callable[[], Harness],
) -> None:
    h = harness_factory()
    h.note_web_access(_tc("fetch_url", url="https://example.com/a"))
    assert _gate(h, _tc("fetch_url", url="https://example.com/b")).effect == "allow"
    assert _gate(h, _tc("fetch_url", url="https://other.example/")).effect == "ask"


def test_note_web_access_ignores_other_tools() -> None:
    h = Harness()
    h.note_web_access(_tc("mail_send", to="a@b.de"))
    assert h.state.web_scopes == set()


def test_web_scopes_survive_a_json_round_trip() -> None:
    s = HarnessState()
    s.web_scopes = {"example.com", WEB_SEARCH_SCOPE}
    raw = json.loads(json.dumps(s.to_dict()))
    assert HarnessState.from_dict(raw).web_scopes == {"example.com", WEB_SEARCH_SCOPE}
    ctx: dict[str, Any] = {}
    Harness(state=s).store(ctx)
    assert Harness.from_run_context(json.loads(json.dumps(ctx))).state.web_scopes == s.web_scopes


def test_the_persons_web_switch_approves_web_search_only() -> None:
    from oc8.agent.control_tools import person_web_consent

    assert person_web_consent(source="chat", context={"web_search": True, "task": "x"}) == {
        WEB_SEARCH_SCOPE
    }
    assert person_web_consent(source="chat", context={"task": "x"}) == frozenset()


def test_a_host_the_person_wrote_this_turn_is_approved_and_no_other() -> None:
    from oc8.agent.control_tools import person_web_consent

    said = "Lies https://Docs.Example.org/guide/1, dann oc8.ai/pricing."
    consent = person_web_consent(source="chat", context={"turn_message": said})
    assert consent == {"docs.example.org", "oc8.ai"}
    assert "other.example" not in consent
    # Only the person's own turn on a chat: not a scheduled run's task text,
    # and not a follow-up nobody wrote.
    assert person_web_consent(source="schedule", context={"task": said}) == frozenset()
    assert (
        person_web_consent(
            source="chat", context={"turn_message": said, "web_search": True, "followup": {}}
        )
        == frozenset()
    )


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
        autonomy="default",
        granted=False,
        record_label="",
        identity=None,
        web_consent=frozenset({"docs.example.org"}),
    )
    assert verdict.effect == "allow"
