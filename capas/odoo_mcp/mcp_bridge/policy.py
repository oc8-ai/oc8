"""What the areas chosen on an Odoo login allow on the direct way.

On this way nothing in Odoo limits the connection to some models, so besides
the login's own rights this is the only gate. The list is a JSON object, an
area or the technical name of a model with a level each. It is judged entry by
entry, and whatever is not understood opens nothing.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from typing import Any, Literal

from mcp_bridge.base_backend import MODEL_NAME

#: `write` includes creating, `delete` includes everything.
Level = Literal["read", "write", "delete"]
_RANK: Mapping[Level, int] = {"read": 1, "write": 2, "delete": 3}
_AREA = "area_"


def _area(chosen: str, only_read: str = "") -> Mapping[str, Level]:
    most: dict[str, Level] = dict.fromkeys(chosen.split(), "delete")
    return most | dict.fromkeys(only_read.split(), "read")


#: The models of each area, with the highest level the area can give.
AREAS: Mapping[str, Mapping[str, Level]] = {
    "area_contacts": _area("res.partner res.partner.category", "res.partner.industry"),
    "area_crm": _area("crm.lead crm.tag", "crm.stage crm.team crm.lost.reason"),
    "area_sales": _area(
        "sale.order sale.order.line",
        "crm.team crm.tag product.product product.template account.tax product.pricelist",
    ),
    "area_helpdesk": _area("helpdesk.ticket helpdesk.tag", "helpdesk.stage helpdesk.team"),
    "area_project": _area(
        "project.project project.task project.tags", "project.task.type project.milestone"
    ),
    "area_products": _area(
        "product.template product.product product.category", "uom.uom account.tax"
    ),
    "area_calendar": _area(
        "calendar.event", "calendar.event.type calendar.alarm calendar.attendee"
    ),
    "area_activities": _area("mail.activity", "mail.activity.type"),
    "area_files": _area("ir.attachment", "mail.message"),
}

#: Hardly any record makes sense without these, so they can be read as soon as
#: anything is open.
_BASICS = (
    "res.users",
    "res.company",
    "res.country",
    "res.country.state",
    "res.currency",
    "res.lang",
    "ir.model",
)
_ONLY_READ = frozenset({"res.users", "res.company", "ir.model", "mail.template", "website.page"})
#: Settings, rights, keys and code: not even by name.
_NEVER = re.compile(
    r"(?:ir|base|base_import|res\.users|ai|iap|payment|fetchmail|mcp|bus)\..*"
    r"|(?:auth|res\.groups|res\.config|res\.device).*"
    r"|(?:certificate|account_edi_proxy_client|change\.password)\..*|l10n_\w+\.certificate.*"
    r"|(?:google|microsoft)\..*credentials.*"
    r"|mail\.(?:ice\.server|partner\.device|push(?:\..*)?)"
    r"|account\.online\.link|amazon\.account|calendar\.provider\.config|whatsapp\.account"
    r"|l10n_ar\.afipws\.connection|l10n_eg_edi\.thumb\.drive"
)
_NOT_NEVER = frozenset({"ir.attachment", "ir.model"})

_WHERE = "the areas of the Odoo login in oc8"


class Policy:
    """`level` is the most that may be done with a model, None for a closed
    one. `models` are the open ones, whether Odoo has them or not."""

    def __init__(
        self,
        levels: Mapping[str, Level] | None = None,
        *,
        damaged: bool = False,
        broken: Iterable[str] = (),
        partly: bool = False,
    ) -> None:
        self._levels = dict(sorted((levels or {}).items()))
        self._damaged = damaged
        #: Models that an entry with an unknown level is about.
        self._broken = frozenset(broken)
        #: Some entry was not understood.
        self._partly = partly

    @classmethod
    def parse(cls, raw: str) -> Policy:
        """Never raises: what is wrong with the list, `reason` tells."""
        if not raw.strip():
            return cls()
        entries = _entries(raw)
        if entries is None:
            return cls(damaged=True)
        levels: dict[str, Level] = {}
        by_name: dict[str, Level | None] = {}
        broken: set[str] = set()
        partly = False
        for name, value in entries.items():
            level = _level(value)
            if name in AREAS:
                if level is None:
                    broken |= AREAS[name].keys()
                    continue
                for model, most in AREAS[name].items():
                    given = min(level, most, key=_RANK.__getitem__)
                    levels[model] = max(levels.get(model, given), given, key=_RANK.__getitem__)
            elif name.startswith(_AREA) or not MODEL_NAME.fullmatch(name):
                partly = True
            elif not _is_never(name):
                by_name[name] = "read" if level and name in _ONLY_READ else level
        for model, chosen in by_name.items():
            levels.pop(model, None)
            if chosen is None:
                broken.add(model)
            else:
                levels[model] = chosen
        if levels:
            for model in _BASICS:
                if model not in by_name:
                    levels.setdefault(model, "read")
        return cls(levels, broken=broken, partly=partly)

    def level(self, model: str) -> Level | None:
        return self._levels.get(model)

    def models(self) -> list[str]:
        return list(self._levels)

    def note(self) -> str | None:
        """What to tell with the open models: an entry that was not understood
        may have been meant to limit one of them."""
        if self._damaged:
            return f"What was chosen under {_WHERE} could not be read. It has to be chosen again."
        if self._broken or self._partly:
            return (
                f"Some of what was chosen under {_WHERE} could not be read and has no effect, so a "
                "model may be closed, or open for more than was meant. It has to be chosen again."
            )
        return None

    def reason(self, model: str) -> str:
        """Why no more may be done with `model`, for the agent. For a closed
        model it is the whole text of the error."""
        if model in self._levels:
            if model in _ONLY_READ:
                return (
                    f"'{model}' can only be read on a direct connection. A higher level under "
                    f"{_WHERE} has no effect."
                )
            return f"What may be done with it is set under {_WHERE}."
        denied = f"Access denied: Model '{model}' is"
        if _is_never(model):
            return (
                f"{denied} never open on a direct connection. Naming it under {_WHERE} has no "
                "effect."
            )
        text = f"{denied} not open. Which models are, is set under {_WHERE}."
        if self._damaged:
            text += " What was chosen there could not be read, so nothing is open."
        elif model in self._broken:
            text += " The level chosen there for this model could not be read."
        elif self._partly:
            text += " Some of what was chosen there could not be read."
        else:
            return text
        return f"{text} It has to be chosen again."


def _entries(raw: str) -> dict[str, Any] | None:
    """None for a text that is no JSON object, or names something twice."""

    def once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        found = dict(pairs)
        if len(found) != len(pairs):
            raise ValueError
        return found

    try:
        entries = json.loads(raw, object_pairs_hook=once)
    except (ValueError, RecursionError):
        return None
    return entries if isinstance(entries, dict) else None


def _level(value: Any) -> Level | None:
    return next((level for level in _RANK if level == value), None)


def _is_never(model: str) -> bool:
    return bool(_NEVER.fullmatch(model)) and model not in _NOT_NEVER


__all__ = ["AREAS", "Level", "Policy"]
