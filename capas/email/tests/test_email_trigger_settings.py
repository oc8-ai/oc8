"""The settings of the "new email" trigger: the folder, offered from the
mailbox's own folders, and the sender and subject filters the poller applies
before a run starts. A trigger saved with only a folder behaves as before."""

from __future__ import annotations

from types import ModuleType
from typing import Any

import pytest

from oc8.events.sources import PollResult
from oc8.triggers.settings import stored_config

FIELDS = {"incoming_protocol": "imap", "incoming_host": "imap.example.com"}


def _mail(n: int, sender: str, subject: str) -> dict[str, Any]:
    return {
        "delivery_id": f"INBOX:1:{n}",
        "payload": {"id": f"INBOX:1:{n}", "from": sender, "subject": subject},
        "summary": f"mail {n}",
    }


MAILS = [
    _mail(1, "Ann <ann@acme.test>", "Invoice 7"),
    _mail(2, "Bob <bob@other.test>", "Lunch?"),
    _mail(3, "shop@ACME.test", "Your ORDER 12"),
]


@pytest.fixture
def polled(source: ModuleType, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The poll's mailbox work replaced: three new mails in whatever folder."""
    folders: list[str] = []

    def fake(
        _fields: dict[str, str], folder: str, _cursor: Any
    ) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
        folders.append(folder)
        return {"last_uid": 3}, [dict(mail) for mail in MAILS], ["skipped by loop protection"]

    monkeypatch.setattr(source, "_poll", fake)
    return folders


async def _ids(source: ModuleType, config: dict[str, Any]) -> list[str]:
    result: PollResult = await source.poll(FIELDS, config, {"last_uid": 0})
    assert result.next_cursor == {"last_uid": 3}
    assert result.skipped == ["skipped by loop protection"]
    return [event.delivery_id for event in result.events]


async def test_a_trigger_with_only_a_folder_fires_for_every_mail_as_before(
    source: ModuleType, polled: list[str]
) -> None:
    assert await _ids(source, {"folder": "Orders"}) == ["INBOX:1:1", "INBOX:1:2", "INBOX:1:3"]
    assert polled == ["Orders"]
    # No folder at all still means the inbox.
    assert len(await _ids(source, {})) == 3
    assert polled[-1] == "INBOX"


async def test_the_sender_filter_keeps_matching_mail_whatever_the_case(
    source: ModuleType, polled: list[str]
) -> None:
    config = {"folder": "INBOX", "from_contains": "@acme.test", "subject_contains": ""}

    assert await _ids(source, config) == ["INBOX:1:1", "INBOX:1:3"]


async def test_several_values_match_when_one_does_and_both_filters_must_hold(
    source: ModuleType, polled: list[str]
) -> None:
    assert await _ids(source, {"subject_contains": "invoice, order"}) == [
        "INBOX:1:1",
        "INBOX:1:3",
    ]
    assert await _ids(source, {"from_contains": "acme", "subject_contains": "order"}) == [
        "INBOX:1:3"
    ]
    # Nothing matches: the cursor still moves on (asserted in `_ids`).
    assert await _ids(source, {"from_contains": "nobody@nowhere.test"}) == []


async def test_a_baseline_fires_nothing_whatever_the_filters(
    source: ModuleType, polled: list[str]
) -> None:
    result = await source.poll(FIELDS, {"from_contains": "acme"}, None)

    assert result.events == [] and result.next_cursor == {"last_uid": 3}


async def test_the_folder_choices_are_the_mailboxs_folders(
    source: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Any] = []

    def folders(account: Any, *, guard: Any = None) -> list[dict[str, Any]]:
        seen.append((account, guard))
        return [{"name": "INBOX"}, {"name": "Archive/2026"}, {"name": ""}]

    class Login(dict[str, str]):
        incoming_protocol = "imap"

    monkeypatch.setattr(source.mailbox.Account, "from_fields", staticmethod(Login))
    monkeypatch.setattr(source.mailbox, "list_folders", folders)

    assert await source.folder_options(FIELDS) == [
        {"value": "INBOX", "label": "INBOX"},
        {"value": "Archive/2026", "label": "Archive/2026"},
    ]
    # Under core's outbound rule, like the poller.
    assert seen == [(FIELDS, source.guard)]


def test_a_trigger_saved_before_the_filters_existed_is_still_valid() -> None:
    from pathlib import Path

    from oc8.capas.discovery import find_plugin
    from oc8.capas.manifest import TriggerDecl, parse_manifest

    capas = Path(__file__).resolve().parents[2]
    discovered = find_plugin("email", [str(capas)])
    assert discovered is not None and discovered.manifest is not None
    decl = parse_manifest(discovered.manifest).triggers[0]
    assert isinstance(decl, TriggerDecl)

    # What an existing row holds: just the folder, as text.
    config, refused = stored_config(decl.config, {"folder": "Orders"})

    assert refused is None
    assert config == {"folder": "Orders", "from_contains": "", "subject_contains": ""}
    assert stored_config(decl.config, {})[0]["folder"] == "INBOX"


def test_an_address_filter_looks_at_the_address_not_at_the_display_name(
    source: ModuleType,
) -> None:
    def wanted(term: str, sender: str) -> bool:
        return bool(source.wanted({"from_contains": term}, {"from": sender, "subject": ""}))

    # A display name is whatever the sender typed: a filter with an "@" is
    # about the address and must not be met by a name that imitates one.
    assert wanted("@acme.test", "Ann <ann@acme.test>")
    assert not wanted("@acme.test", '"boss@acme.test" <someone@evil.test>')
    assert not wanted("@acme.test", "ann@acme.test.evil.example <x@evil.test>")
    assert wanted("ANN@ACME.TEST", "ann@acme.test")
    # "@acme.test" is the domain, a full address the address: neither is met
    # by a longer domain that merely starts the same.
    assert not wanted("@acme.test", "ann@acme.test.evil.example")
    assert not wanted("ann@acme.test", "joann@acme.test")
    # Without an "@" it is a word: found in the address or in the name.
    assert wanted("ann", "Somebody <ann@acme.test>")
    assert wanted("support", "Support Team <help@acme.test>")
    assert not wanted("support", "Ann <ann@acme.test>")
    # A From that cannot be read as an address matches no address filter.
    assert not wanted("@acme.test", "not an address")
