"""Models whose rows belong to records of other models.

An attachment, a message or an activity is kept in one table for all of Odoo,
and a field of the row names the model it belongs to. Whoever may read such a
table must not see through it what belongs to a model that is closed.

The table comes from Odoo's public source and, for Enterprise, from the field
lists of an Odoo 19: every stored model that names the model of another record
and holds something of that record, be it text, a file, a name or an address.
A model that is not listed but is built alike counts as well, so one of a
customer is not forgotten; `ONLY_POINTS` are those known to have a life of
their own.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from mcp_bridge.fields import related_path

ATTACHMENT = "ir.attachment"
MESSAGE = "mail.message"


@dataclass(frozen=True, slots=True)
class Owned:
    """`owners` are pairs of fields: the name of the owner's model, and the id
    of the record there. A row without them belongs to whatever the row of
    `behind` belongs to that its field `link` leads to. `named_by` are the
    links to `ir.model` that set one of the names.

    A row and the one behind it may name each other, such as a document and
    its file. The row then belongs to nobody through that link."""

    owners: tuple[tuple[str, str], ...] = ()
    link: str | None = None
    behind: str = MESSAGE
    named_by: Mapping[str, str] = field(default_factory=dict)


_RECORD = ("res_model", "res_id")
_THREAD = ("model", "res_id")

OWNED: Mapping[str, Owned] = {
    ATTACHMENT: Owned((_RECORD,)),
    MESSAGE: Owned((_THREAD,)),
    "mail.activity": Owned((_RECORD,), named_by={"res_model_id": "res_model"}),
    "mail.followers": Owned((_RECORD,)),
    "mail.mail": Owned((_THREAD,), link="mail_message_id"),
    "mail.scheduled.message": Owned((_THREAD,)),
    "mail.notification": Owned(link="mail_message_id"),
    "mail.tracking.value": Owned(link="mail_message_id"),
    "mail.message.reaction": Owned(link="message_id"),
    "mail.message.translation": Owned(link="message_id"),
    "mail.message.schedule": Owned(link="mail_message_id"),
    "mail.link.preview": Owned(link="message_id"),  # before Odoo 19
    "mail.message.link.preview": Owned(link="message_id"),
    "mail.group.message": Owned(link="mail_message_id"),
    "chatbot.message": Owned(link="mail_message_id"),
    "sms.sms": Owned(link="mail_message_id"),
    "whatsapp.message": Owned(link="mail_message_id"),
    "snailmail.letter": Owned((_THREAD,)),
    "mailing.trace": Owned((_THREAD,)),
    "rating.rating": Owned(
        (_RECORD, ("parent_res_model", "parent_res_id")),
        named_by={"res_model_id": "res_model", "parent_res_model_id": "parent_res_model"},
    ),
    "card.card": Owned((_RECORD,)),
    "data_recycle.record": Owned((("res_model_name", "res_id"),)),
    "data_merge.record": Owned((("res_model_name", "res_id"),)),
    "data_cleaning.record": Owned((("res_model_name", "res_id"),)),
    "marketing.participant": Owned(
        (("model_name", "res_id"),), named_by={"model_id": "model_name"}
    ),
    "marketing.trace": Owned(link="participant_id", behind="marketing.participant"),
    # From the OCA. `model_name` is the label of the model there.
    "auditlog.log": Owned((("model_model", "res_id"),), named_by={"model_id": "model_model"}),
    "auditlog.log.line": Owned(link="log_id", behind="auditlog.log"),
    "auditlog.log.line.view": Owned(link="log_id", behind="auditlog.log"),
    # These wrap an attachment and take over its fields.
    "documents.document": Owned((_RECORD,), link="attachment_id", behind=ATTACHMENT),
    "product.document": Owned((_RECORD,), link="ir_attachment_id", behind=ATTACHMENT),
    "quotation.document": Owned((_RECORD,), link="ir_attachment_id", behind=ATTACHMENT),
    "spreadsheet.revision": Owned((_RECORD,)),
    "studio.approval.entry": Owned((_THREAD,)),
}

#: Built like an owned model, but the row is a record of its own (a meeting
#: made from an opportunity) or a setting about a model. Such a row is shown
#: whatever it points at. To make it point at a record changes that record,
#: though: Odoo puts an activity on it. See `points_at`.
ONLY_POINTS = frozenset(
    {
        "calendar.event",
        "ir.actions.act_window",
        "ir.cron",
        "ir.model.data",
        "mail.activity.plan.template",
        "res.users.settings.embedded.action",
        "website.controller.page",
        "website.page",
    }
)

#: Links besides `res_id` with which a meeting is put on a record: Odoo logs it
#: there. A list of those known, as other links to a record leave it alone.
LOGGED_ON = frozenset({("calendar.event", "opportunity_id"), ("calendar.event", "applicant_id")})


#: Fields that name the owner's model in a model that is not in the table. The
#: technical name comes before `model_name`, which can be a label.
OWNER_NAMES = ("res_model", "model", "res_model_name", "model_model", "model_name")


#: Of a model whose rows belong to others, but its fields do not tell to which.
#: Nothing can be read or changed there.
UNTOLD = Owned()


def looks_owned(known: Mapping[str, Mapping[str, Any]]) -> Owned | None:
    """The same for a model that is not in the table, by its fields: a text of
    `OWNER_NAMES` next to a number `res_id`, or one that is taken over from an
    owned model through a link. Both have to be stored or related: a computed
    one cannot be searched. A name taken over from further away is for
    `owners.owned_by` to follow."""

    def is_there(name: str, *kinds: str) -> bool:
        entry = known.get(name, {})
        return entry.get("type") in kinds and bool(entry.get("store") or entry.get("related"))

    for name in OWNER_NAMES:
        if not is_there(name, "char", "selection"):
            continue
        has_id = is_there("res_id", "integer", "many2one_reference")
        owners = ((name, "res_id"),) if has_id else ()
        link, *rest = related_path(known[name])
        behind = str(known.get(link, {}).get("relation"))
        if rest and behind in OWNED:
            return Owned(owners, link=link, behind=behind)
        if owners:
            return Owned(owners)
    return None


def points_at(known: Mapping[str, Mapping[str, Any]]) -> Owned | None:
    """The fields with which a row of an `ONLY_POINTS` model names a record or
    a model. None for one that names neither by itself. Where the field with
    the name is not to be seen, its usual one is given, so it is missed."""
    links = [
        name
        for name, entry in known.items()
        if entry.get("type") == "many2one" and entry.get("relation") == "ir.model"
    ]
    if "res_id" not in known and not links:
        return None
    names = [n for n in OWNER_NAMES if known.get(n, {}).get("type") in ("char", "selection")]
    names = names or [OWNER_NAMES[0]]
    return Owned(tuple((n, "res_id") for n in names), named_by=dict.fromkeys(links, names[0]))


def holds_only_own_rows(model: str, definition: Mapping[str, Any], owned: Owned) -> bool:
    """Whether a link of `model` to rows that are `owned` leads only to those
    of the linking record. That is so for a one2many over the id of the owner,
    such as `message_ids`: there Odoo itself adds the condition that the row
    names this model. The rows of a message follow the message, and those of
    a file the file unless they can have another owner as well."""
    inverse = definition.get("relation_field")
    if definition.get("type") != "one2many" or definition.get("related") or not inverse:
        return False
    if len(owned.owners) == 1 and inverse == owned.owners[0][1]:
        return definition.get("relation") in OWNED  # else the id may be a plain number
    if owned.owners and owned.behind != MESSAGE:
        return False
    return model == owned.behind and inverse == owned.link
