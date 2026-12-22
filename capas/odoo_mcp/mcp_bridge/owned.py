"""Models whose rows belong to records of other models.

An attachment, a message or an activity is kept in one table for all of Odoo,
and a field of the row names the model it belongs to. Whoever may read such a
table must not see through it what belongs to a model that is closed.

The table comes from Odoo's public source and, for Enterprise, from the field
lists of an Odoo 19: every stored model that names the model of another record
and holds something of that record, be it text, a file, a name or an address.
A model that is not listed but has the same two fields counts as well, so one
of a customer is not forgotten; `ONLY_POINTS` are those known to have a life of
their own.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

ATTACHMENT = "ir.attachment"
MESSAGE = "mail.message"


@dataclass(frozen=True, slots=True)
class Owned:
    """`owners` are pairs of fields: the name of the owner's model, and the id
    of the record there. A row without them belongs to whatever the row of
    `behind` belongs to that its field `link` leads to. `named_by` are the
    links to `ir.model` that set one of the names. `origins` are more links,
    with their models, to records whose content the row has taken over.

    A row and the one behind it may name each other, such as a document and
    its file. The row then belongs to nobody through that link."""

    owners: tuple[tuple[str, str], ...] = ()
    link: str | None = None
    behind: str = MESSAGE
    named_by: Mapping[str, str] = field(default_factory=dict)
    origins: tuple[tuple[str, str], ...] = ()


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
    # These wrap an attachment and take over its fields.
    "documents.document": Owned((_RECORD,), link="attachment_id", behind=ATTACHMENT),
    "product.document": Owned((_RECORD,), link="ir_attachment_id", behind=ATTACHMENT),
    "quotation.document": Owned((_RECORD,), link="ir_attachment_id", behind=ATTACHMENT),
    "spreadsheet.revision": Owned((_RECORD,)),
    "studio.approval.entry": Owned((_THREAD,)),
    # The text of a file, cut into pieces.
    "ai.embedding": Owned(link="attachment_id", behind=ATTACHMENT),
    "ai.agent.source": Owned(
        link="attachment_id",
        behind=ATTACHMENT,
        origins=(("document_id", "documents.document"), ("article_id", "knowledge.article")),
    ),
}

#: Built like an owned model, but the row is a record of its own (a meeting
#: made from an opportunity) or a setting about a model.
ONLY_POINTS = frozenset(
    {
        "calendar.event",
        "ir.actions.act_window",
        "ir.model.data",
        "res.users.settings.embedded.action",
    }
)


#: The fields `looks_owned` looks at.
TELLING = frozenset({"res_model", "model", "res_id"})


def looks_owned(definitions: Mapping[str, Mapping[str, Any]]) -> Owned | None:
    """The same for a model that is not in the table, by its fields: a stored
    `res_model` or `model` with a text, next to a stored number `res_id`."""

    def is_stored(name: str, *kinds: str) -> bool:
        known = definitions.get(name, {})
        return known.get("type") in kinds and known.get("store") is True

    if not is_stored("res_id", "integer", "many2one_reference"):
        return None
    for pair in (_RECORD, _THREAD):
        if is_stored(pair[0], "char", "selection"):
            return Owned((pair,))
    return None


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
    if owned.origins or (owned.owners and owned.behind != MESSAGE):
        return False
    return model == owned.behind and inverse == owned.link
