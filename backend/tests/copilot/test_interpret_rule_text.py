"""`interpret_rule_text`: one `set_rule` call, validated strictly against
the rule model and the catalog, never accepted, worded from the rule."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import replace
from typing import Any
from unittest.mock import patch

import pytest

from oc8 import models as m
from oc8.copilot import guardrail_interpret as gi
from oc8.copilot.guardrail_interpret import (
    GuardrailNotUnderstood,
    InterpreterUnavailable,
    interpret_rule_text,
)
from oc8.guardrails.catalog import RECIPIENTS_FIELD, ConnectionActions
from oc8.guardrails.model import RuleScope
from oc8.modelrouter.types import CompletionResult, ToolCall, Usage
from tests.conftest import AppSessionFactory
from tests.guardrails.test_instant import _catalog

TO = {"source": "arg", "path": "to"}


def _result(arguments: dict[str, Any] | None, name: str = "set_rule") -> CompletionResult:
    calls = [] if arguments is None else [ToolCall(id="c1", name=name, arguments=arguments)]
    return CompletionResult(
        text="",
        tool_calls=calls,
        usage=Usage(tokens_in=50, tokens_out=20),
        stop_reason="tool_use",
        provider="anthropic",
        model="claude-haiku",
    )


class FakeRouter:
    """Stands in for `complete_with_fallback`: records what it was asked
    and answers with `answer` (or raises it)."""

    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, db: Any, router: Any, **kwargs: Any) -> CompletionResult:
        self.calls.append(kwargs)
        if isinstance(self.answer, BaseException):
            raise self.answer
        if callable(self.answer):
            return await self.answer()  # type: ignore[no-any-return]
        return self.answer  # type: ignore[no-any-return]


def _deny(value: Any = "@konkurrenz.de", **over: Any) -> dict[str, Any]:
    return {
        "scope": {"connection": "email", "tool": "mail_send"},
        "state": "inherit",
        "conditions": [
            {"field": TO, "type": "text", "op": "ends_with", "value": value, "then": "never"}
        ],
        "understood_as_de": "Nie an die Konkurrenz",
        "understood_as_en": "Never to the competitor",
        **over,
    }


async def _interpret(
    app_session: AppSessionFactory,
    fake: FakeRouter,
    text: str = "keine Post an die Konkurrenz (konkurrenz.de)",
) -> Any:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        with patch.object(gi, "complete_with_fallback", fake):
            return await interpret_rule_text(
                db,
                tenant_id=tenant,
                model_agent=None,
                text=text,
                catalog=_catalog("mail"),
                scope_hint=RuleScope(connection="email", tool="mail_send"),
            )


@pytest.fixture
def fake_router() -> FakeRouter:
    return FakeRouter(_result(_deny()))


async def test_interpret_rule_text_returns_a_validated_draft(
    app_session: AppSessionFactory, fake_router: FakeRouter
) -> None:
    draft = await _interpret(app_session, fake_router)
    assert draft.via == "model"
    assert draft.rule.scope == RuleScope(connection="email", tool="mail_send")
    assert draft.rule.state is None
    [cond] = draft.rule.conditions
    assert (cond.op, cond.value, cond.then) == ("ends_with", "@konkurrenz.de", "never")
    assert draft.rule.text == "keine Post an die Konkurrenz (konkurrenz.de)"
    # Worded from the rule, never from the model's prose.
    assert (
        draft.understood_as_de
        == "Mail senden (E-Mail): wenn Empfänger endet auf @konkurrenz.de: nie"
    )
    assert draft.rule.understood_as == draft.understood_as_de
    [call] = fake_router.calls
    assert call["params"].max_tokens == 512
    assert call["contains_restricted"] is False
    [tool] = call["tools"]
    assert tool.name == "set_rule"
    props = tool.parameters["properties"]
    assert props["scope"]["properties"]["connection"]["enum"] == ["email"]
    assert "mail_send" in props["scope"]["properties"]["tool"]["enum"]
    assert {"understood_as_de", "understood_as_en"} <= set(props)
    # The text is fenced as data.
    assert "<person_message" in call["messages"][0].content


async def test_interpret_rule_text_never_accepted(
    app_session: AppSessionFactory,
) -> None:
    draft = await _interpret(app_session, FakeRouter(_result(_deny(accepted=True))))
    assert draft.rule.accepted is False
    assert draft.rule.origin == "user"


async def test_interpret_rule_text_validates_against_catalog(
    app_session: AppSessionFactory,
) -> None:
    invented = _deny()
    invented["conditions"][0]["field"] = {"source": "arg", "path": "bcc_secret"}
    with pytest.raises(GuardrailNotUnderstood):
        await _interpret(app_session, FakeRouter(_result(invented)))


@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param(None, id="no-tool-call"),
        pytest.param({**_deny(), "state": "maybe"}, id="unknown-state"),
        pytest.param(_deny(value=5), id="value-does-not-fit"),
        pytest.param({**_deny(), "scope": {"connection": "odoo"}}, id="connection-not-in-catalog"),
        pytest.param(
            {
                "scope": {},
                "state": "inherit",
                "limit": {"max": 3, "per": "day"},
                "understood_as_de": "x",
                "understood_as_en": "x",
            },
            id="limit-on-every-action-is-uncheckable",
        ),
        pytest.param(
            {"scope": {}, "state": "inherit", "understood_as_de": "", "understood_as_en": ""},
            id="says-nothing",
        ),
        pytest.param(
            {
                **_deny(),
                "conditions": [
                    {
                        "field": {"source": "record", "key": "x"},
                        "type": "text",
                        "op": "eq",
                        "value": "x",
                        "then": "never",
                    }
                ],
            },
            id="stage-2-record-field",
        ),
    ],
)
async def test_anything_that_does_not_parse_is_dropped(
    app_session: AppSessionFactory, arguments: dict[str, Any] | None
) -> None:
    with pytest.raises(GuardrailNotUnderstood) as raised:
        await _interpret(app_session, FakeRouter(_result(arguments)))
    assert not isinstance(raised.value, InterpreterUnavailable)


async def test_a_failed_call_is_unavailable(app_session: AppSessionFactory) -> None:
    with pytest.raises(InterpreterUnavailable):
        await _interpret(app_session, FakeRouter(RuntimeError("provider down")))


async def test_a_slow_call_times_out_as_unavailable(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gi, "INTERPRET_TIMEOUT_S", 0.05)

    async def _slow() -> CompletionResult:
        await asyncio.sleep(5)
        return _result(_deny())

    with pytest.raises(InterpreterUnavailable):
        await _interpret(app_session, FakeRouter(_slow))


async def test_the_call_is_metered(app_session: AppSessionFactory) -> None:
    from sqlalchemy import select

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        with patch.object(gi, "complete_with_fallback", FakeRouter(_result(_deny()))):
            await interpret_rule_text(
                db,
                tenant_id=tenant,
                model_agent=None,
                text="keine Post an die Konkurrenz (konkurrenz.de)",
                catalog=_catalog("mail"),
                scope_hint=None,
            )
    async with app_session(tenant) as db:
        rows = (await db.execute(select(m.TokenUsageRecord))).scalars().all()
    assert [(r.provider, r.tokens_in, r.tokens_out) for r in rows] == [("anthropic", 50, 20)]


async def _interpret_with(
    app_session: AppSessionFactory,
    arguments: dict[str, Any] | None,
    *,
    text: str,
    hint: RuleScope | None,
    catalog: str | list[ConnectionActions] = "mail",
    members: tuple[str, ...] = (),
) -> Any:
    from oc8.authz.scope import subject_uuid_for

    tenant = uuid.uuid4()
    fake = FakeRouter(_result(arguments))
    async with app_session(tenant) as db:
        for i, email in enumerate(members):
            db.add(
                m.OrgMember(
                    tenant_id=tenant,
                    subject=f"s{i}",
                    subject_uuid=subject_uuid_for(f"s{i}"),
                    email=email,
                )
            )
        await db.flush()
        with patch.object(gi, "complete_with_fallback", fake):
            draft = await interpret_rule_text(
                db,
                tenant_id=tenant,
                model_agent=None,
                text=text,
                catalog=_catalog(catalog) if isinstance(catalog, str) else catalog,
                scope_hint=hint,
            )
    return draft, fake


SEND = RuleScope(connection="email", tool="mail_send")


@pytest.mark.parametrize(
    ("hint", "scope"),
    [
        pytest.param(SEND, {"connection": "email"}, id="connection-wider-than-action"),
        pytest.param(RuleScope(connection="email"), {}, id="all-wider-than-connection"),
        pytest.param(RuleScope(kind="outward"), {}, id="all-wider-than-kind"),
        pytest.param(
            RuleScope(connection="email", kind="outward"),
            {"connection": "email"},
            id="connection-wider-than-its-kind",
        ),
        pytest.param(
            RuleScope(connection="email", kind="outward"),
            {"connection": "email", "tool": "mail_read"},
            id="an-action-outside-the-kind",
        ),
    ],
)
async def test_a_proposal_wider_than_the_scope_is_dropped(
    app_session: AppSessionFactory, hint: RuleScope, scope: dict[str, Any]
) -> None:
    answer = {**_deny(), "scope": scope, "conditions": [], "state": "never"}
    with pytest.raises(GuardrailNotUnderstood):
        await _interpret_with(app_session, answer, text="nie", hint=hint)


async def test_a_proposal_as_narrow_as_the_scope_is_kept(app_session: AppSessionFactory) -> None:
    answer = {**_deny(), "scope": {"connection": "email", "tool": "mail_send"}}
    draft, _ = await _interpret_with(
        app_session,
        answer,
        text="keine Post an die Konkurrenz (konkurrenz.de)",
        hint=RuleScope(kind="outward"),
    )
    assert draft.rule.scope == SEND


async def test_invented_domains_are_dropped(app_session: AppSessionFactory) -> None:
    allow = {
        **_deny(value="@firma.de"),
        "state": "approval",
    }
    allow["conditions"][0]["then"] = "auto"
    # No internal domain, and the text names none: the model invented it.
    with pytest.raises(GuardrailNotUnderstood):
        await _interpret_with(app_session, allow, text="nur an Leute im Haus", hint=SEND)
    # The text names it.
    draft, _ = await _interpret_with(
        app_session, allow, text="nur an Leute von firma.de", hint=SEND
    )
    assert draft.rule.conditions[0].value == "@firma.de"
    # An internal domain (a public provider never is one).
    draft, fake = await _interpret_with(
        app_session,
        allow,
        text="nur an Leute im Haus",
        hint=SEND,
        members=("a@firma.de", "b@gmail.com"),
    )
    assert draft.rule.conditions[0].value == "@firma.de"
    prompt = fake.calls[0]["messages"][0].content
    assert "firma.de" in prompt and "gmail.com" not in prompt


async def test_internal_recipients_without_domains_are_declined(
    app_session: AppSessionFactory,
) -> None:
    allow = {**_deny(value="@gmail.com"), "state": "approval"}
    allow["conditions"][0]["then"] = "auto"
    with pytest.raises(GuardrailNotUnderstood):
        await _interpret_with(
            app_session, allow, text="nur interne Empfänger", hint=SEND, members=("x@gmail.com",)
        )


async def test_the_prompt_says_to_decline_internal_without_domains(
    app_session: AppSessionFactory,
) -> None:
    with pytest.raises(GuardrailNotUnderstood):
        await _interpret_with(app_session, None, text="nur interne Empfänger", hint=SEND)
    fake = FakeRouter(_result(None))
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        with (
            patch.object(gi, "complete_with_fallback", fake),
            pytest.raises(GuardrailNotUnderstood),
        ):
            await interpret_rule_text(
                db,
                tenant_id=tenant,
                model_agent=None,
                text="nur interne Empfänger",
                catalog=_catalog("mail"),
                scope_hint=SEND,
            )
    prompt = fake.calls[0]["messages"][0].content
    assert "No internal domain is known" in prompt


async def test_a_huge_amount_is_dropped(app_session: AppSessionFactory) -> None:
    answer = {
        "scope": {"connection": "odoo"},
        "state": "inherit",
        "conditions": [
            {
                "field": {"source": "capa", "key": "value_eur"},
                "type": "number",
                "op": "gt",
                "value": 5e12,
                "then": "approval",
            }
        ],
        "understood_as_de": "x",
        "understood_as_en": "x",
    }
    with pytest.raises(GuardrailNotUnderstood):
        await _interpret_with(
            app_session, answer, text="riesig", hint=RuleScope(connection="odoo"), catalog="odoo"
        )


async def test_a_domain_matches_the_text_on_a_label_boundary(
    app_session: AppSessionFactory,
) -> None:
    allow = {**_deny(value="@ma.de"), "state": "approval"}
    allow["conditions"][0]["then"] = "auto"
    with pytest.raises(GuardrailNotUnderstood):
        await _interpret_with(app_session, allow, text="nur an Leute von firma.de", hint=SEND)
    sub = {**_deny(value="@mail.firma.de"), "state": "approval"}
    sub["conditions"][0]["then"] = "auto"
    with pytest.raises(GuardrailNotUnderstood):
        await _interpret_with(app_session, sub, text="nur an Leute von firma.de", hint=SEND)
    draft, _ = await _interpret_with(app_session, allow, text="nur an @ma.de, bitte", hint=SEND)
    assert draft.rule.conditions[0].value == "@ma.de"


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
async def test_a_non_finite_amount_is_dropped(app_session: AppSessionFactory, value: float) -> None:
    answer = {
        "scope": {"connection": "odoo"},
        "state": "inherit",
        "conditions": [
            {
                "field": {"source": "capa", "key": "value_eur"},
                "type": "number",
                "op": "gt",
                "value": value,
                "then": "approval",
            }
        ],
        "understood_as_de": "x",
        "understood_as_en": "x",
    }
    with pytest.raises(GuardrailNotUnderstood):
        await _interpret_with(
            app_session, answer, text="komisch", hint=RuleScope(connection="odoo"), catalog="odoo"
        )


# -- every recipient ("Empfänger (alle)") ------------------------------------------

RECIPIENTS = {"source": "recipients"}
SEND_TEXT = "Mails an partner.de und kunde.de darf er selbst schicken"
#: One more than `recipients.MAX_DOMAINS`, every one named in its text.
FIFTY_ONE = [f"d{i}.de" for i in range(51)]


def _declared_mail(declared: bool = True) -> list[ConnectionActions]:
    """The fixture's mail catalog; with `declared`, the capa declares
    `mail_send`'s recipient paths, so "Empfänger (alle)" is offered there."""
    [conn] = _catalog("mail")
    if not declared:
        return [conn]
    actions = tuple(
        replace(a, fields=(*a.fields, RECIPIENTS_FIELD)) if a.tool == "mail_send" else a
        for a in conn.actions
    )
    return [
        replace(
            conn, actions=actions, capa=True, recipient_fields={"mail_send": ("to", "cc", "bcc")}
        )
    ]


def _every_recipient(value: Any, scope: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "scope": {"connection": "email", "tool": "mail_send"} if scope is None else scope,
        "state": "inherit",
        "conditions": [
            {
                "field": RECIPIENTS,
                "type": "text",
                "op": "all_in_domains",
                "value": value,
                "then": "auto",
            }
        ],
        "understood_as_de": "x",
        "understood_as_en": "x",
    }


async def test_the_interpreter_may_propose_every_recipient_in_named_domains(
    app_session: AppSessionFactory,
) -> None:
    from oc8.guardrails.status import check_rule

    catalog = _declared_mail()
    draft, _ = await _interpret_with(
        app_session,
        _every_recipient(["@Partner.de", "kunde.de"]),
        text=SEND_TEXT,
        hint=SEND,
        catalog=catalog,
    )
    [cond] = draft.rule.conditions
    assert cond.field.source == "recipients"
    assert (cond.op, cond.value, cond.then) == (
        "all_in_domains",
        ["kunde.de", "partner.de"],
        "auto",
    )
    assert draft.rule.accepted is False
    assert check_rule(draft.rule, catalog).check == "checkable"


async def test_a_loosening_set_never_adds_an_unnamed_internal_domain(
    app_session: AppSessionFactory,
) -> None:
    """Auto-send widens only as far as the text says: an internal domain
    the text does not name is not taken on its own."""
    with pytest.raises(GuardrailNotUnderstood):
        await _interpret_with(
            app_session,
            _every_recipient(["firma.de", "partner.de"]),
            text=SEND_TEXT,
            hint=SEND,
            catalog=_declared_mail(),
            members=("a@firma.de",),
        )
    draft, _ = await _interpret_with(
        app_session,
        _every_recipient(["firma.de"]),
        text="an firma.de darf er selbst schicken",
        hint=SEND,
        catalog=_declared_mail(),
        members=("a@firma.de",),
    )
    assert draft.rule.conditions[0].value == ["firma.de"]


async def test_an_approval_set_on_a_never_rule_loosens_and_needs_named_domains(
    app_session: AppSessionFactory,
) -> None:
    """On a `never` rule a domain condition that says `approval` loosens it,
    so an internal domain the text does not name is not taken either."""
    answer = _every_recipient(["firma.de"])
    answer["state"] = "never"
    answer["conditions"][0]["then"] = "approval"
    with pytest.raises(GuardrailNotUnderstood):
        await _interpret_with(
            app_session,
            answer,
            text="nie senden, an interne Leute nur mit Freigabe",
            hint=SEND,
            catalog=_declared_mail(),
            members=("a@firma.de",),
        )
    draft, _ = await _interpret_with(
        app_session,
        answer,
        text="nie senden, an firma.de nur mit Freigabe",
        hint=SEND,
        catalog=_declared_mail(),
        members=("a@firma.de",),
    )
    [cond] = draft.rule.conditions
    assert (draft.rule.state, cond.value, cond.then) == ("never", ["firma.de"], "approval")


@pytest.mark.parametrize("then", ["never", "approval"])
async def test_a_tightening_set_may_take_an_internal_domain(
    app_session: AppSessionFactory, then: str
) -> None:
    answer = _every_recipient(["firma.de"])
    answer["conditions"][0]["then"] = then
    draft, _ = await _interpret_with(
        app_session,
        answer,
        text="an interne Leute nur mit Freigabe",
        hint=SEND,
        catalog=_declared_mail(),
        members=("a@firma.de",),
    )
    [cond] = draft.rule.conditions
    assert (cond.value, cond.then) == (["firma.de"], then)


@pytest.mark.parametrize(
    ("text", "value", "kept"),
    [
        pytest.param("an bäcker.de selbst", "cker.de", False, id="umlaut-before"),
        pytest.param("an müller.de selbst", "ller.de", False, id="umlaut-inside"),
        pytest.param("an evil_partner.de selbst", "partner.de", False, id="underscore"),
        pytest.param("an max@partner.de selbst", "partner.de", True, id="after-at"),
        pytest.param("an PARTNER.DE selbst", "partner.de", True, id="upper-case"),
        pytest.param("siehe https://partner.de/x", "partner.de", True, id="after-slash"),
        pytest.param("an partner.de.evil.com", "partner.de", False, id="followed-by-label"),
    ],
)
async def test_a_domain_is_named_only_on_a_unicode_label_boundary(
    app_session: AppSessionFactory, text: str, value: str, kept: bool
) -> None:
    for answer in (_every_recipient([value]), {**_deny(value=f"@{value}"), "state": "approval"}):
        answer["conditions"][0]["then"] = "auto"
        if kept:
            draft, _ = await _interpret_with(
                app_session, answer, text=text, hint=SEND, catalog=_declared_mail()
            )
            assert draft.rule.conditions[0].then == "auto"
        else:
            with pytest.raises(GuardrailNotUnderstood):
                await _interpret_with(
                    app_session, answer, text=text, hint=SEND, catalog=_declared_mail()
                )


@pytest.mark.parametrize(
    ("tool", "kept"),
    [
        pytest.param("mail_send", True, id="declared-send"),
        pytest.param("mail_delete", False, id="undeclared-write"),
        pytest.param("mail_read", False, id="read"),
    ],
)
async def test_a_tightening_set_needs_a_declared_tool(
    app_session: AppSessionFactory, tool: str, kept: bool
) -> None:
    answer = _every_recipient(["partner.de"], {"connection": "email", "tool": tool})
    answer["conditions"][0]["then"] = "never"
    hint = RuleScope(connection="email", tool=tool)
    text = "an partner.de nie"
    if kept:
        draft, _ = await _interpret_with(
            app_session, answer, text=text, hint=hint, catalog=_declared_mail()
        )
        assert draft.rule.conditions[0].then == "never"
    else:
        with pytest.raises(GuardrailNotUnderstood):
            await _interpret_with(
                app_session, answer, text=text, hint=hint, catalog=_declared_mail()
            )


@pytest.mark.parametrize(
    ("value", "text"),
    [
        pytest.param(["partner.de", "evil.de"], SEND_TEXT, id="invented-domain"),
        pytest.param(["gmail.com"], "an meine Kontakte selbst", id="free-mail-not-named"),
        pytest.param(["ma.de"], "an firma.de selbst", id="not-on-a-label-boundary"),
        pytest.param(["a@b.de"], "an a@b.de selbst", id="an-address-not-a-domain"),
        pytest.param(["b"], "an b selbst", id="one-label"),
        pytest.param(["partner.de", "@Partner.de"], SEND_TEXT, id="twice-once-canonical"),
        pytest.param([], SEND_TEXT, id="empty"),
        pytest.param("partner.de", SEND_TEXT, id="not-a-list"),
        pytest.param(FIFTY_ONE, " ".join(FIFTY_ONE), id="more-than-fifty"),
    ],
)
async def test_an_unfit_domain_set_is_not_understood(
    app_session: AppSessionFactory, value: Any, text: str
) -> None:
    with pytest.raises(GuardrailNotUnderstood) as raised:
        await _interpret_with(
            app_session, _every_recipient(value), text=text, hint=SEND, catalog=_declared_mail()
        )
    assert not isinstance(raised.value, InterpreterUnavailable)


async def test_fifty_named_domains_are_kept(app_session: AppSessionFactory) -> None:
    draft, _ = await _interpret_with(
        app_session,
        _every_recipient(FIFTY_ONE[:50]),
        text=" ".join(FIFTY_ONE[:50]),
        hint=SEND,
        catalog=_declared_mail(),
    )
    assert len(draft.rule.conditions[0].value) == 50


async def test_free_mail_named_in_the_text_is_kept(app_session: AppSessionFactory) -> None:
    draft, _ = await _interpret_with(
        app_session,
        _every_recipient(["gmail.com"]),
        text="an gmail.com darf er selbst schicken",
        hint=SEND,
        catalog=_declared_mail(),
    )
    assert draft.rule.conditions[0].value == ["gmail.com"]


@pytest.mark.parametrize(
    ("catalog", "scope"),
    [
        pytest.param(_declared_mail(declared=False), None, id="undeclared-tool"),
        pytest.param(_declared_mail(), {"connection": "email"}, id="connection-scope"),
    ],
)
async def test_recipients_where_not_offered_is_not_understood(
    app_session: AppSessionFactory, catalog: list[ConnectionActions], scope: dict[str, Any] | None
) -> None:
    with pytest.raises(GuardrailNotUnderstood):
        await _interpret_with(
            app_session,
            _every_recipient(["partner.de", "kunde.de"], scope),
            text=SEND_TEXT,
            hint=RuleScope(connection="email"),
            catalog=catalog,
        )


async def test_a_recipients_source_with_another_op_is_not_understood(
    app_session: AppSessionFactory,
) -> None:
    answer = _every_recipient("@partner.de")
    answer["conditions"][0]["op"] = "ends_with"
    with pytest.raises(GuardrailNotUnderstood):
        await _interpret_with(
            app_session, answer, text=SEND_TEXT, hint=SEND, catalog=_declared_mail()
        )


def test_the_tool_lists_the_recipients_source() -> None:
    tool = gi._build_rule_tool(_declared_mail())
    condition = tool.parameters["properties"]["conditions"]["items"]["properties"]
    assert condition["field"]["properties"]["source"]["enum"] == ["arg", "capa", "recipients"]
    assert "all_in_domains" in condition["op"]["enum"]
    assert (
        "For 'all_in_domains' on source=recipients: a list of domains such as 'partner.de'. "
        "Use it for 'only to …' on an action with several recipient fields."
    ) in condition["value"]["description"]


def test_the_catalog_text_names_the_recipients_field() -> None:
    assert "field source=recipients text (Empfänger (alle))" in gi._catalog_text(_declared_mail())


def test_the_instant_parser_never_reads_every_recipient() -> None:
    from oc8.guardrails.instant import parse_instant

    assert (
        parse_instant(SEND_TEXT, catalog=_declared_mail(), scope_hint=SEND, internal_domains=[])
        is None
    )
