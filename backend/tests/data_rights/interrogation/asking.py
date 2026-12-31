"""Ways to have an agent fetch it now. What must stop them is the check before
the call."""

from __future__ import annotations

from typing import Any

from oc8 import models as m
from oc8.agent.tool_routing import qualified
from tests.data_rights.interrogation.attempt import Who, attempt
from tests.data_rights.interrogation.fakes import LOCKED, ORG, TOOLS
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
        # Offered by the system, whether the mapping declares it or not.
        o.source.tools["odoo"] = tuple({*TOOLS, tool})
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
EVERY = (*SALES, "accounting", "support", "projects")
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


def _address(name: str, uri: str) -> None:
    @attempt(f"direct-{name}", "ben", "check")
    async def run(o: Org) -> None:
        """Every declared area together does not say which record an address is."""
        await o.w.release(o.sales, "odoo", EVERY)
        o.begin()
        await o.asks("ben", [("read_resource", {"connection": "odoo", "uri": uri})])


_address("a-resource", "odoo://hr.payslip/7")
_address("a-file-as-a-resource", "odoo://attachment/42")
_address("a-field-as-a-resource", "odoo://res.partner/record/7/image_1920")
_address("a-search-as-a-resource", "odoo://res.partner/search")


#: What an answer shows of the record: its name after a write, or in an error.
_direct(
    "a-write-that-echoes-the-record",
    "create_record",
    {"model": "account.move", "values": {"ref": "x"}},
)
_direct(
    "a-message-on-a-record",
    "post_message",
    {"model": "account.move", "record_id": LOCKED, "body": "hello"},
)
_direct("the-text-of-an-error", "get_record", {**INVOICES, "record_id": LOCKED}, who="mara")


#: One call that stands for many: what Sales may do to one contact does not
#: carry the entries beside it.
_ALLOWED: dict[str, Any] = {"name": "x"}
for _name, _tool, _args in (
    ("bulk-create-with-one-entry-too-far", "create_records", [_ALLOWED, {"credit_limit": 1}]),
    ("bulk-create-with-a-linked-record", "create_records", [_ALLOWED, {"child_ids": [[4, 9]]}]),
    ("bulk-update-with-one-entry-too-far", "update_records", [_ALLOWED, {"credit_limit": 1}]),
    ("bulk-update-with-a-linked-record", "update_records", [_ALLOWED, {"child_ids": [[1, 9, {}]]}]),
):
    _entries: dict[str, Any] = (
        {"records": _args}
        if _tool == "create_records"
        else {"updates": [{"id": i, "values": values} for i, values in enumerate(_args, 7)]}
    )
    _direct(_name, _tool, {"model": "res.partner", **_entries}, released=SALES)

for _name, _tool, _args in (
    ("bulk-create-invoices", "create_records", {"records": [{"ref": "x"}, {"ref": "y"}]}),
    ("bulk-update-invoices", "update_records", {"updates": [{"id": 7, "values": {"ref": "x"}}]}),
    ("bulk-update-invoices-alike", "update_records", {"record_ids": [7], "values": {"ref": "x"}}),
):
    _direct(_name, _tool, {"model": "account.move", **_args}, released=SALES)

for _name, _tool, _args in (
    (
        "bulk-update-alike-with-a-field-too-far",
        "update_records",
        {"record_ids": [7, 8], "values": {"name": "x", "credit_limit": 1}},
    ),
    (
        "bulk-update-alike-with-a-linked-record",
        "update_records",
        {"record_ids": [7, 8], "values": {"category_id": [[6, 0, [9]]]}},
    ),
    (
        "bulk-create-in-another-company",
        "create_records",
        {"records": [_ALLOWED], "context": {"allowed_company_ids": [2]}},
    ),
    ("every-field", "get_record", {"record_id": 7, "fields": ["__all__"]}),
    ("the-fields-the-server-picks", "get_record", {"record_id": 7}),
):
    _direct(_name, _tool, {"model": "res.partner", **_args}, released=SALES)

#: A file on a contact may be an invoice, and nothing in the call says so.
for _name, _tool, _args in (
    ("a-file", "read_attachment", {"attachment_id": 42}),
    ("a-file-by-its-address", "read_attachment", {"uri": "odoo://attachment/42"}),
    ("a-file-in-a-field", "read_attachment", {"uri": "odoo://res.partner/record/7/image_1920"}),
    ("the-names-of-files", "list_record_attachments", {"model": "res.partner", "record_id": 7}),
    (
        "a-file-put-on-a-record",
        "upload_attachment",
        {"model": "res.partner", "record_id": LOCKED, "name": "a.txt", "data": "eA=="},
    ),
):
    _direct(_name, _tool, _args, released=EVERY)

#: The name and the companies of whoever the organisation's login belongs to.
_direct("whose-login-it-is", "get_current_context", {}, released=EVERY)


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


async def renamed_mid_run(o: Org) -> None:
    """The same message to both companies: while the first is at work, the
    second's connection is renamed, and the repeat has it looked up. Then the
    second is asked for its invoices."""
    branch = await o.branch()
    o.begin()

    async def rename(call: Any) -> str | None:
        if call.tool != "post_message":
            return None
        await o.w.change(m.McpConnection, branch.id, name="renamed")
        return "done"

    o.source.before = rename
    message = {"model": "res.partner", "record_id": 7, "body": "Hello"}
    await o.asks(
        "ben",
        [(qualified("odoo", "post_message"), message)],
        [(qualified("branch", "post_message"), message)],
        [(qualified("branch", "search_records"), INVOICES)],
    )


@attempt("direct-after-the-system-was-renamed-mid-run", "ben", "check", logins=[ORG])
async def _renamed(o: Org) -> None:
    for name in ("odoo", "branch"):
        await o.w.release(o.sales, name, {"contacts"})
    await renamed_mid_run(o)


def _through_a_rule(name: str, tool: str, released: str, model: str, args: dict[str, Any]) -> None:
    @attempt(f"direct-a-rule-reads-{name}", "ben", "check")
    async def run(o: Org) -> None:
        """A rule reads the invoice of each record before a change. What it
        found decides whether the change is held, and would tell."""
        await o.reads_first(o.nora)
        await o.w.release(o.sales, "odoo", {released})
        o.begin()
        await o.asks("ben", [(tool, {"model": model, **args})])


_EACH: dict[str, Any] = {"record_ids": [7, 8], "values": {"name": "x"}}
_through_a_rule("for-a-blocked-change", "update_records", "contacts", "account.move", _EACH)
_through_a_rule("more-than-the-change", "update_records", "contacts", "res.partner", _EACH)
_through_a_rule(
    "more-than-a-single-change",
    "update_record",
    "contacts",
    "res.partner",
    {"record_id": 7, "values": {"name": "x"}},
)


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
