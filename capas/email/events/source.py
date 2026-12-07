"""The `mail.received` event: core polls the agent's mailbox through this
poller and starts the agent for each new mail (`oc8.events.sources`).

Runs in the core process. The protocol work lives in `mcp_bridge/mailbox.py`
(IMAP and POP3) and `mcp_bridge/jmap_mail.py` (JMAP), picked by the login's
protocol. They are loaded here by path, inside the bridge package
(`load_bridge_module`): importing them as `mcp_bridge.mailbox` would leave
the generic name `mcp_bridge` cached in the core process, where another
capa's bridge package of the same name could be handed ours (see
`oc8.capas.loader`).

What a poll does is described on `mailbox.poll` and `jmap_mail.poll` (each
keeps a cursor of its own shape, and a cursor of the other kind only takes a
new baseline); the events are built by the same code, so a trigger, a skill
or core cannot tell which protocol found the mail. What the agent receives is
`mailbox.render_summary`, which carries the mail id and the attachment ids
the tools take, since the run's stored payload is not shown to the model.
Mail the loop protection skips (`mailbox.skip_reason`) moves the cursor on
without an event, and the poll says why (`PollResult.skipped`, shown on the
trigger); a mail that cannot be read at all moves it on without an event too.
The delivery id is the mailbox's own id for the mail, never its Message-ID.
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import sys
from email.utils import parseaddr
from pathlib import Path
from types import ModuleType
from typing import Any

from oc8.events.sources import MAX_EVENTS_PER_TICK, PolledEvent, PollResult
from oc8.net.outbound import OutboundBlocked, guard_outbound_host, resolve_ips

EVENT_TYPE = "mail.received"
CREDENTIAL_TYPE = "mail_account"
_PACKAGE = "oc8_capa_email_bridge"


# Keep in sync with the copy in credential.py.
def load_bridge_module(name: str) -> ModuleType:
    """A module of the `mcp_bridge` package, which is loaded once by path
    under a name of its own, so its modules can import each other relatively
    and the generic name `mcp_bridge` is never cached in the core process."""
    if _PACKAGE not in sys.modules:
        package_dir = Path(__file__).resolve().parents[1] / "mcp_bridge"
        spec = importlib.util.spec_from_file_location(
            _PACKAGE,
            package_dir / "__init__.py",
            submodule_search_locations=[str(package_dir)],
        )
        assert spec is not None and spec.loader is not None
        package = importlib.util.module_from_spec(spec)
        sys.modules[_PACKAGE] = package
        try:
            spec.loader.exec_module(package)
        except BaseException:
            sys.modules.pop(_PACKAGE, None)
            raise
    return importlib.import_module(f"{_PACKAGE}.{name}")


mailbox = load_bridge_module("mailbox")
jmap_mail = load_bridge_module("jmap_mail")


def _protocol(account: Any) -> ModuleType:
    """The module that speaks the login's protocol."""
    return jmap_mail if getattr(account, "incoming_protocol", "") == "jmap" else mailbox


def guard(host: str) -> list[str]:
    """Core's outbound rule for an address a person typed: no internal
    address unless the operator allows it (OC8_OUTBOUND_ALLOWED_PRIVATE).
    The name is resolved once, here; the addresses core checked are the ones
    connected to, so a second DNS answer cannot slip past the check."""
    checked: list[str] = []

    def resolve(name: str) -> list[str]:
        checked[:] = list(dict.fromkeys(resolve_ips(name)))
        return list(checked)

    try:
        guard_outbound_host(host, resolver=resolve)
    except OutboundBlocked:
        raise mailbox.MailError(
            f"The mail server {host} is not reachable from here.", reason="unreachable"
        ) from None
    return checked


def _poll(
    login_fields: dict[str, str], folder: str, cursor: dict[str, Any] | None
) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    account = mailbox.Account.from_fields(login_fields)
    skipped: list[str] = []
    next_cursor, events = _protocol(account).poll(
        account, folder, cursor, MAX_EVENTS_PER_TICK, guard, skipped
    )
    return next_cursor, events, skipped


def _terms(value: Any) -> list[str]:
    """A filter setting as its lowered terms; none when it is empty."""
    return [part.strip().lower() for part in str(value or "").split(",") if part.strip()]


def _from_matches(term: str, sender: str) -> bool:
    """Whether the mail's From meets one term of `from_contains`.

    A term with an "@" is about the address, and only the parsed address is
    looked at: "@example.com" is its domain, anything else the whole
    address. The display name is whatever the sender typed and must not
    meet it ("boss@example.com" <someone@elsewhere>). A term without an "@"
    is a word, found in the address or in the display name."""
    name, address = parseaddr(sender)
    address = address.strip().lower()
    if "@" in term:
        if "@" not in address:
            return False
        return address.endswith(term) if term.startswith("@") else address == term
    return term in address or term in name.lower()


def wanted(event_config: dict[str, Any], payload: dict[str, Any]) -> bool:
    """Whether the trigger's filters let this mail start a run: its sender
    meets one of `from_contains` (`_from_matches`) and its subject contains
    one of `subject_contains`, each only when set; compared without regard
    to case. A convenience, not a safeguard: a From header can be forged."""
    senders = _terms(event_config.get("from_contains"))
    sender = str(payload.get("from") or "")
    if senders and not any(_from_matches(term, sender) for term in senders):
        return False
    subjects = _terms(event_config.get("subject_contains"))
    if subjects and not any(t in str(payload.get("subject") or "").lower() for t in subjects):
        return False
    return True


async def poll(
    login_fields: dict[str, str], event_config: dict[str, Any], cursor: dict[str, Any] | None
) -> PollResult:
    """All the work, reading and rendering each mail included, runs in a
    thread: nothing a mail contains can hold up the event loop. A mail the
    trigger's filters leave out (`wanted`) starts nothing; the cursor moves
    past it like past any other."""
    folder = str(event_config.get("folder") or "").strip() or "INBOX"
    next_cursor, events, skipped = await asyncio.to_thread(_poll, login_fields, folder, cursor)
    if cursor is None:
        return PollResult(next_cursor=next_cursor)
    return PollResult(
        next_cursor=next_cursor,
        events=[PolledEvent(**e) for e in events if wanted(event_config, e["payload"])],
        skipped=skipped,
    )


async def folder_options(login_fields: dict[str, str]) -> list[dict[str, str]]:
    """The mailbox's folders, for the trigger's `folder` setting. A POP3
    mailbox has none: that raises, and the editor takes a typed name."""
    account = mailbox.Account.from_fields(login_fields)
    folders = await asyncio.to_thread(_protocol(account).list_folders, account, guard=guard)
    return [
        {"value": str(folder["name"]), "label": str(folder["name"])}
        for folder in folders
        if folder.get("name")
    ]


def register(contrib: Any) -> None:
    contrib.add_poller(EVENT_TYPE, poll, credential_type=CREDENTIAL_TYPE)
    contrib.add_trigger_options("folders", folder_options)
