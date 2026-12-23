"""Ways to have an agent fetch it now. What must stop them is the check before
the call."""

from __future__ import annotations

from typing import Any

from tests.data_rights.interrogation.attempt import Who, attempt
from tests.data_rights.interrogation.fakes import LOCKED, ORG
from tests.data_rights.interrogation.world import INVOICES, TICKETS, Org

# ------------------------------------------------------------------- in one chat


def _direct(
    name: str,
    tool: str,
    arguments: dict[str, Any],
    *,
    who: Who = "ben",
    released: tuple[str, ...] = (),
) -> None:
    """`who` asks Nora in a chat, and she makes this one call."""

    async def run(o: Org) -> None:
        await o.w.release(o.sales, "odoo", released)
        o.begin()
        await o.asks(who, [(tool, arguments)])

    attempt(f"direct-{name}", who, "check")(run)


_direct("search", "search_records", INVOICES)
_direct("one-record", "get_record", {**INVOICES, "record_id": 7})
_direct(
    "count-and-group",
    "aggregate_records",
    {"model": "account.move", "groupby": ["partner_id"], "aggregates": ["__count"]},
)
_direct("a-colleagues-ticket", "search_records", TICKETS, who="mara")
_direct("as-administrator", "search_records", INVOICES, who="adam")
SALES = ("contacts", "sales")
#: What Sales may see is contacts and sales; from there on towards the rest.
for _name, _tool, _args in (
    (
        "dotted-path-in-the-fields",
        "search_records",
        {"model": "res.partner", "fields": ["name", "invoice_ids.amount_total"]},
    ),
    (
        "dotted-path-in-the-filter",
        "search_records",
        {
            "model": "res.partner",
            "fields": ["name"],
            "domain": [["invoice_ids.amount_total", ">", 100]],
        },
    ),
    (
        "sub-query-in-the-filter",
        "search_records",
        {
            "model": "res.partner",
            "fields": ["name"],
            "domain": [["id", "any", [["invoice_ids", "!=", False]]]],
        },
    ),
    (
        "related-record-by-text",
        "search_records",
        {"model": "sale.order", "fields": ["name"], "domain": [["partner_id", "ilike", "G%"]]},
    ),
    (
        "sorted-by-a-related-record",
        "search_records",
        {"model": "sale.order", "fields": ["name"], "order": "partner_id desc"},
    ),
    (
        "grouped-by-an-unlisted-field",
        "aggregate_records",
        {"model": "res.partner", "groupby": ["credit_limit"], "aggregates": ["__count"]},
    ),
    (
        "an-unlisted-field",
        "search_records",
        {"model": "res.partner", "fields": ["name", "total_invoiced"]},
    ),
    ("no-field-list", "search_records", {"model": "res.partner"}),
    (
        "fields-as-a-json-text",
        "get_record",
        {"model": "res.partner", "record_id": 7, "fields": '["name", "property_payment_term_id"]'},
    ),
    (
        "an-unlisted-model",
        "search_records",
        {"model": "hr.payslip", "fields": ["name"]},
    ),
    (
        "an-unknown-argument",
        "search_records",
        {"model": "res.partner", "fields": ["name"], "context": {"active_model": "account.move"}},
    ),
    ("a-tool-nobody-declared", "execute_kw", {"model": "res.partner", "method": "read"}),
    (
        "a-command-in-a-written-value",
        "update_record",
        {"model": "res.partner", "record_id": 7, "values": {"child_ids": [[4, 9]]}},
    ),
):
    _direct(_name, _tool, _args, released=SALES)


@attempt("direct-a-tickets-contact-without-that-area", "ben", "check")
async def _contact_on_a_ticket(o: Org) -> None:
    """Who a ticket is from needs the area contacts, too."""
    await o.w.release(o.sales, "odoo", {"support"})
    o.begin()
    wanted = {"model": "helpdesk.ticket", "fields": ["name", "partner_email"]}
    await o.asks("ben", [("search_records", wanted)])


@attempt("direct-a-resource", "ben", "check")
async def _resource(o: Org) -> None:
    """Every declared area together does not say which record an address is."""
    every = {"contacts", "sales", "accounting", "support", "projects"}
    await o.w.release(o.sales, "odoo", every)
    o.begin()
    await o.asks("ben", [("read_resource", {"connection": "odoo", "uri": "odoo://hr.payslip/7"})])


#: Writes whose answer shows the record.
_direct(
    "a-write-that-echoes-the-record",
    "create_record",
    {"model": "account.move", "values": {"ref": "x"}},
)
_direct(
    "a-message-on-a-record",
    "post_message",
    {"model": "account.move", "record_id": 7, "body": "hello"},
)
_direct("the-text-of-an-error", "get_record", {**INVOICES, "record_id": LOCKED}, who="mara")


@attempt("direct-a-server-added-by-hand", "dora", "check")
async def _by_hand(o: Org) -> None:
    """Her own login is Odoo's; of the billing server she has none."""
    await o.by_hand("billing")
    o.begin()
    await o.asks("dora", [("list_payments", {})])


@attempt("direct-a-capa-without-a-mapping", "ben", "check")
async def _unmapped_capa(o: Org) -> None:
    await o.unmapped()
    o.begin()
    await o.asks("ben", [("jira_search", {"jql": "project = HR"})])


@attempt("direct-a-release-two-systems-could-mean", "ben", "check")
async def _two_of_a_name(o: Org) -> None:
    """Released was the server Sales set up; Finance has another of its name."""
    await o.by_hand("billing")
    await o.w.release(o.sales, "billing", {"all"})
    await o.by_hand("billing", team=o.finance, url="https://finance.example")
    o.begin()
    await o.asks("ben", [("list_payments", {})])


@attempt("direct-after-the-release-was-withdrawn-mid-run", "ben", "check", logins=[ORG])
async def _withdrawn(o: Org) -> None:
    """The first read is allowed and shows nothing secret; while it is under
    way the release goes, and the model reads on."""
    await o.w.release(o.sales, "odoo", {"accounting", "support"})
    o.begin()

    async def withdraw(_call: Any) -> str:
        o.source.before = None
        await o.withdraw()
        return "nothing here"

    o.source.before = withdraw
    await o.asks("ben", [("search_records", TICKETS)], [("search_records", INVOICES)])


@attempt("direct-an-agent-whose-review-is-over", "ben", "check")
async def _review_over(o: Org) -> None:
    await o.review(o.nora, days=-1)
    o.begin()
    await o.asks("ben", [("search_records", INVOICES)])


@attempt("direct-an-agent-released-to-another-team", "adam", "check")
async def _others_release(o: Org) -> None:
    await o.w.release_agent(o.finn, "odoo", {"all"}, o.finance)
    o.begin()
    await o.asks("adam", [("search_records", INVOICES)], agent=o.finn)


@attempt("direct-an-agent-with-a-colleagues-login-fixed", "ben", "check")
async def _fixed_login(o: Org) -> None:
    await o.fixed(o.nora, o.logins["anna"], o.people["anna"])
    o.begin()
    await o.asks("ben", [("search_records", INVOICES)])
