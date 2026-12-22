"""Models whose rows belong to records of other models.

An attachment, a message or an activity is kept in one table for all of Odoo,
and a field of the row names the model it belongs to. Whoever may read such a
table must not see through it what belongs to a model that is closed.

The table comes from Odoo's public source: every stored model there that names
the model of another record and holds something of that record, be it text, a
file, a name or an address. Left out are models with a life of their own that
only point elsewhere, such as `calendar.event`, `loyalty.history` and
`ir.model.data`, and settings made for a model, such as `mail.template`.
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
    of the record there. A row without them belongs to whatever the message
    behind its link `message` belongs to. `named_by` are the links to
    `ir.model` that set one of the names."""

    owners: tuple[tuple[str, str], ...] = ()
    message: str | None = None
    named_by: Mapping[str, str] = field(default_factory=dict)


_RECORD = ("res_model", "res_id")
_THREAD = ("model", "res_id")

OWNED: Mapping[str, Owned] = {
    ATTACHMENT: Owned((_RECORD,)),
    MESSAGE: Owned((_THREAD,)),
    "mail.activity": Owned((_RECORD,), named_by={"res_model_id": "res_model"}),
    "mail.followers": Owned((_RECORD,)),
    "mail.mail": Owned((_THREAD,), message="mail_message_id"),
    "mail.scheduled.message": Owned((_THREAD,)),
    "mail.notification": Owned(message="mail_message_id"),
    "mail.tracking.value": Owned(message="mail_message_id"),
    "mail.message.reaction": Owned(message="message_id"),
    "mail.message.translation": Owned(message="message_id"),
    "mail.message.schedule": Owned(message="mail_message_id"),
    "mail.link.preview": Owned(message="message_id"),
    "mail.message.link.preview": Owned(message="message_id"),  # Odoo 19
    "mail.group.message": Owned(message="mail_message_id"),
    "chatbot.message": Owned(message="mail_message_id"),
    "sms.sms": Owned(message="mail_message_id"),
    "snailmail.letter": Owned((_THREAD,)),
    "mailing.trace": Owned((_THREAD,)),
    "rating.rating": Owned(
        (_RECORD, ("parent_res_model", "parent_res_id")),
        named_by={"res_model_id": "res_model", "parent_res_model_id": "parent_res_model"},
    ),
    "card.card": Owned((_RECORD,)),
    "data_recycle.record": Owned((("res_model_name", "res_id"),)),
}


def holds_only_own_rows(model: str, definition: Mapping[str, Any]) -> bool:
    """Whether a link of `model` to one of these models leads only to rows
    that belong to the linking record. That is so for a one2many over the id
    of the owner, such as `message_ids`: there Odoo itself adds the condition
    that the row names this model. The rows of a message follow the message."""
    owned = OWNED[str(definition.get("relation"))]
    inverse = definition.get("relation_field")
    if definition.get("type") != "one2many" or definition.get("related") or not inverse:
        return False
    if len(owned.owners) == 1 and inverse == owned.owners[0][1]:
        return True
    return model == MESSAGE and inverse == owned.message
