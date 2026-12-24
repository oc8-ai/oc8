"""A message from outside through each shipped messenger and mailbox: what its
event stores, and which calls stay in its conversation."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select

from oc8 import models as m
from oc8.capas.discovery import find_plugin
from oc8.capas.manifest import parse_manifest
from oc8.events.sources import PolledEvent
from oc8.triggers.scheduler import fire_trigger
from tests.connections.helpers import oauth_row
from tests.data_rights.gates import Gate
from tests.data_rights.rights import odoo

Call = tuple[str, dict[str, Any]]


@dataclass(frozen=True)
class Messenger:
    capa: str
    event: str
    payload: dict[str, Any]
    #: Calls that answer the message, react to it or mark it.
    replies: list[Call]
    #: Calls that read it and what is attached to it.
    reads: list[Call]
    #: Calls that send or read something else.
    others: list[Call]
    #: The sign-in provider, where the login is no credential.
    provider: str = ""
    #: A second payload of another shape (a direct message, a chat), with the
    #: calls that stay in that one.
    also: list[tuple[dict[str, Any], list[Call]]] = field(default_factory=list)


_MS = {"userId": "help@acme.test"}
_GM = {"mailbox": "help@acme.test"}
_CHANNEL = {"conversation_id": "19:c@thread.tacv2;messageid=100", "team_id": "19:t@thread.tacv2"}
_IN_CHANNEL = {"team_id": "19:t@thread.tacv2", "channel_id": "19:c@thread.tacv2"}

MESSENGERS = [
    Messenger(
        "discord",
        "discord.message_received",
        {
            "channel_id": "11",
            "message_id": "22",
            "author_id": "33",
            "text": "Hello",
            "attachments": [{"id": "44", "name": "a.pdf"}],
        },
        replies=[
            ("discord_reply", {"channel_id": "11", "message_id": "22", "text": "Hi"}),
            ("discord_add_reaction", {"channel_id": "11", "message_id": "22", "emoji": "x"}),
        ],
        reads=[
            ("discord_get_message", {"channel_id": "11", "message_id": "22"}),
            (
                "discord_get_attachment",
                {"channel_id": "11", "message_id": "22", "attachment_id": "44"},
            ),
        ],
        others=[
            ("discord_reply", {"channel_id": "12", "message_id": "22", "text": "Hi"}),
            ("discord_reply", {"channel_id": "11", "message_id": "23", "text": "Hi"}),
            ("discord_send_message", {"channel_id": "11", "text": "Hi"}),
            ("discord_get_message", {"channel_id": "11", "message_id": "23"}),
            (
                "discord_get_attachment",
                {"channel_id": "11", "message_id": "22", "attachment_id": "45"},
            ),
            ("discord_read_messages", {"channel_id": "11"}),
        ],
    ),
    Messenger(
        "slack",
        "slack.message_received",
        {
            "channel_id": "C1",
            "message_id": "C1:1.1",
            "thread_id": "C1:1.1",
            "text": "Hello",
            "attachments": [{"id": "F1", "name": "a.pdf"}],
        },
        replies=[
            ("slack_reply", {"message_id": "C1:1.1", "text": "Hi"}),
            ("slack_add_reaction", {"message_id": "C1:1.1", "emoji": "x"}),
        ],
        reads=[
            ("slack_get_message", {"message_id": "C1:1.1"}),
            ("slack_get_attachment", {"file_id": "F1"}),
        ],
        others=[
            ("slack_reply", {"message_id": "C2:1.1", "text": "Hi"}),
            ("slack_send_message", {"channel_id": "C1", "text": "Hi"}),
            ("slack_get_message", {"message_id": "C1:1.2"}),
            ("slack_get_attachment", {"file_id": "F2"}),
            ("slack_read_messages", {"channel_id": "C1"}),
        ],
    ),
    Messenger(
        "teams",
        "teams.message_received",
        {
            "message_id": "101",
            "thread_id": "100",
            "conversation_type": "channel",
            **_CHANNEL,
            **_IN_CHANNEL,
        },
        replies=[("teams_reply", {**_CHANNEL, "message_id": "101", "text": "Hi"})],
        reads=[
            ("teams_get_message", {**_IN_CHANNEL, "message_id": "101", "thread_id": "100"}),
        ],
        others=[
            ("teams_reply", {**_CHANNEL, "message_id": "102", "text": "Hi"}),
            (
                "teams_reply",
                {**_CHANNEL, "message_id": "101", "text": "Hi", "mention_user_ids": ["29:x"]},
            ),
            ("teams_get_message", {**_IN_CHANNEL, "message_id": "102", "thread_id": "100"}),
            # May link a file of the channel its writer cannot open.
            (
                "teams_get_attachment",
                {**_IN_CHANNEL, "message_id": "101", "thread_id": "100", "file_id": "f1"},
            ),
            ("teams_read_messages", _IN_CHANNEL),
        ],
        also=[
            (
                {
                    "message_id": "7",
                    "conversation_id": "19:g@thread.v2",
                    "chat_id": "19:g@thread.v2",
                    "conversation_type": "groupChat",
                },
                [
                    (
                        "teams_reply",
                        {"conversation_id": "19:g@thread.v2", "message_id": "7", "text": "Hi"},
                    ),
                    ("teams_get_message", {"chat_id": "19:g@thread.v2", "message_id": "7"}),
                    (
                        "teams_get_attachment",
                        {"chat_id": "19:g@thread.v2", "message_id": "7", "file_id": "f1"},
                    ),
                ],
            ),
        ],
    ),
    Messenger(
        "email",
        "mail.received",
        {
            "id": "INBOX:1:7",
            "reply_id": "INBOX:1:7",
            "folder": "INBOX",
            "from": "Carl <carl@customer.test>",
            "subject": "Hello",
            "attachments": [{"id": "1", "name": "a.pdf"}],
        },
        replies=[
            ("mail_reply", {"id": "INBOX:1:7", "body": "Hi"}),
            ("mail_mark_read", {"id": "INBOX:1:7", "read": True}),
            ("mail_draft", {"reply_to": "INBOX:1:7", "body": "Hi"}),
            ("mail_move", {"id": "INBOX:1:7", "folder": "Done"}),
        ],
        reads=[
            ("mail_get", {"id": "INBOX:1:7"}),
            ("mail_get_attachment", {"id": "INBOX:1:7", "attachment_id": "1"}),
        ],
        others=[
            ("mail_reply", {"id": "INBOX:1:8", "body": "Hi"}),
            ("mail_reply", {"id": "INBOX:1:7", "body": "Hi", "reply_all": True}),
            ("mail_reply", {"id": "INBOX:1:7", "body": "Hi", "attachments": ["f"]}),
            ("mail_send", {"to": ["carl@customer.test"], "subject": "Hi", "body": "Hi"}),
            ("mail_draft", {"reply_to": "INBOX:1:8", "body": "Hi"}),
            ("mail_draft", {"to": ["carl@customer.test"], "subject": "Hi", "body": "Hi"}),
            ("mail_draft", {"reply_to": "INBOX:1:7", "to": ["eve@evil.test"], "body": "Hi"}),
            ("mail_draft", {"reply_to": "INBOX:1:7", "bcc": ["eve@evil.test"], "body": "Hi"}),
            ("mail_draft", {"reply_to": "INBOX:1:7", "reply_all": True, "body": "Hi"}),
            ("mail_draft", {"reply_to": "INBOX:1:7", "attachments": ["f"], "body": "Hi"}),
            ("mail_move", {"id": "INBOX:1:8", "folder": "Done"}),
            ("mail_move", {"id": "INBOX:1:7", "folder": ["Done", "INBOX"]}),
            ("mail_list_folders", {}),
            # Moving is no way round this one: `mail_move` refuses the trash.
            ("mail_delete", {"id": "INBOX:1:7"}),
            ("mail_get", {"id": "INBOX:1:8"}),
            ("mail_get_attachment", {"id": "INBOX:1:8", "attachment_id": "1"}),
            ("mail_get_attachment", {"id": "INBOX:1:7", "attachment_id": "2"}),
            ("mail_search", {"query": "invoice"}),
        ],
    ),
    Messenger(
        "microsoft365",
        "mail.received",
        {
            "id": "AA",
            "mailbox": "help@acme.test",
            "folder": "inbox",
            "conversation_id": "conv",
            "from": "Carl <carl@customer.test>",
            "from_address": "carl@customer.test",
            "attachments": [{"name": "a.pdf"}],
        },
        replies=[
            (
                "mail_reply",
                {"messageId": "AA", "recipients": ["carl@customer.test"], "body": "Hi", **_MS},
            ),
            (
                "mail_create_reply_draft",
                {"messageId": "AA", "recipients": ["carl@customer.test"], "body": "Hi", **_MS},
            ),
        ],
        reads=[
            ("mail_get", {"messageId": "AA", **_MS}),
            ("mail_list_attachments", {"messageId": "AA", **_MS}),
            ("mail_get_attachment", {"messageId": "AA", "attachmentId": "1", **_MS}),
            # Graph answers this one with the mail.
            ("mail_mark_read", {"messageId": "AA", "isRead": True, **_MS}),
            ("mail_move", {"messageId": "AA", "destinationFolderId": "archive", **_MS}),
        ],
        others=[
            (
                "mail_reply",
                {"messageId": "AA", "recipients": ["eve@evil.test"], "body": "Hi", **_MS},
            ),
            (
                "mail_reply",
                {
                    "messageId": "AA",
                    "recipients": ["carl@customer.test", "eve@evil.test"],
                    "cc": ["eve@evil.test"],
                    "body": "Hi",
                    **_MS,
                },
            ),
            (
                "mail_reply",
                {
                    "messageId": "AA",
                    "recipients": ["carl@customer.test"],
                    "bcc": ["eve@evil.test"],
                    "body": "Hi",
                    **_MS,
                },
            ),
            *(
                (
                    "mail_create_reply_draft",
                    {
                        "messageId": "AA",
                        "recipients": ["carl@customer.test"],
                        "body": "Hi",
                        **_MS,
                        **change,
                    },
                )
                for change in (
                    {"messageId": "BB"},
                    {"recipients": ["eve@evil.test"]},
                    {"cc": ["eve@evil.test"]},
                    {"replyAll": True},
                    {"attachments": ["f"]},
                    {"userId": "boss@acme.test"},
                )
            ),
            (
                "mail_create_draft",
                {"to": ["carl@customer.test"], "subject": "Hi", "body": "Hi", **_MS},
            ),
            ("mail_move", {"messageId": "BB", "destinationFolderId": "archive", **_MS}),
            ("mail_move", {"messageId": "AA", "destinationFolderId": "archive"}),
            ("mail_move_many", {"messageIds": ["AA"], "destinationFolderId": "archive", **_MS}),
            ("mail_list_folders", _MS),
            ("mail_delete", {"messageId": "AA", **_MS}),
            # Without a mailbox it is the connection's default one.
            ("mail_get", {"messageId": "AA"}),
            ("mail_get", {"messageId": "AA", "userId": "boss@acme.test"}),
            ("mail_get", {"messageId": "BB", **_MS}),
            ("mail_get_attachment", {"messageId": "BB", "attachmentId": "1", **_MS}),
            (
                "mail_forward",
                {
                    "messageId": "AA",
                    "to": ["eve@evil.test"],
                    "recipients": ["eve@evil.test"],
                    **_MS,
                },
            ),
            (
                "mail_reply_all",
                {"messageId": "AA", "recipients": ["carl@customer.test"], "body": "Hi", **_MS},
            ),
            ("mail_search", {"query": "invoice", **_MS}),
        ],
        provider="microsoft",
    ),
    Messenger(
        "google_workspace",
        "mail.received",
        {
            "id": "g1",
            "thread_id": "t1",
            "mailbox": "help@acme.test",
            "from": "Carl <carl@customer.test>",
            "from_address": "carl@customer.test",
            "attachments": [{"name": "a.pdf"}],
        },
        replies=[
            (
                "gmail_reply",
                {"messageId": "g1", "to": ["carl@customer.test"], "body": "Hi", **_GM},
            ),
            (
                "gmail_create_draft",
                {"to": ["carl@customer.test"], "subject": "Re: Hello", "body": "Hi", **_GM},
            ),
        ],
        reads=[
            ("gmail_get", {"messageId": "g1", **_GM}),
            ("gmail_get_attachment", {"messageId": "g1", "partId": "1", **_GM}),
            # Gmail answers with every label the mail has.
            (
                "gmail_modify_labels",
                {
                    "messageId": "g1",
                    "addLabelIds": ["Label_1", "Label_2"],
                    "removeLabelIds": ["INBOX"],
                    **_GM,
                },
            ),
        ],
        others=[
            *(
                (
                    "gmail_create_draft",
                    {
                        "to": ["carl@customer.test"],
                        "subject": "Re: Hello",
                        "body": "Hi",
                        **_GM,
                        **change,
                    },
                )
                for change in (
                    {"to": ["eve@evil.test"]},
                    {"to": ["carl@customer.test", "eve@evil.test"]},
                    {"cc": ["eve@evil.test"]},
                    {"attachments": ["f"]},
                    {"mailbox": "boss@acme.test"},
                )
            ),
            (
                "gmail_create_draft",
                {"to": ["carl@customer.test"], "subject": "Re: Hello", "body": "Hi"},
            ),
            ("gmail_modify_labels", {"messageId": "g2", "addLabelIds": ["Label_1"], **_GM}),
            ("gmail_modify_labels", {"messageId": "g1", "addLabelIds": ["Label_1"]}),
            ("gmail_modify_labels", {"messageId": "g1", "addLabelIds": [["Label_1"]], **_GM}),
            ("gmail_list_labels", _GM),
            ("gmail_reply", {"messageId": "g1", "to": ["eve@evil.test"], "body": "Hi", **_GM}),
            (
                "gmail_reply",
                {
                    "messageId": "g1",
                    "to": ["carl@customer.test", "eve@evil.test"],
                    "body": "Hi",
                    **_GM,
                },
            ),
            (
                "gmail_reply",
                {
                    "messageId": "g1",
                    "to": ["carl@customer.test"],
                    "cc": ["eve@evil.test"],
                    "body": "Hi",
                    **_GM,
                },
            ),
            ("gmail_reply", {"threadId": "t1", "to": ["carl@customer.test"], "body": "Hi", **_GM}),
            ("gmail_get", {"messageId": "g2", **_GM}),
            ("gmail_get", {"messageId": "g1"}),
            ("gmail_get_attachment", {"messageId": "g2", "partId": "1", **_GM}),
            ("gmail_get_attachment", {"messageId": "g1", "attachmentId": "zz", **_GM}),
            ("gmail_search", {"query": "invoice", **_GM}),
        ],
        provider="google",
    ),
    Messenger(
        "whatsapp",
        "whatsapp.message_received",
        {
            "from": "491701234567",
            "message_id": "wamid.1",
            "media_id": "m1",
            "type": "image",
            "text": "Hello",
        },
        replies=[
            ("whatsapp_send_message", {"to": "491701234567", "text": "Hi"}),
            ("whatsapp_react", {"to": "491701234567", "message_id": "wamid.1", "emoji": "x"}),
            ("whatsapp_mark_read", {"message_id": "wamid.1"}),
        ],
        reads=[("whatsapp_get_media", {"media_id": "m1"})],
        others=[
            ("whatsapp_send_message", {"to": "491709999999", "text": "Hi"}),
            ("whatsapp_send_message", {"to": "491701234567", "text": "Hi", "files": ["f"]}),
            ("whatsapp_react", {"to": "491701234567", "message_id": "wamid.2", "emoji": "x"}),
            ("whatsapp_mark_read", {"message_id": "wamid.2"}),
            ("whatsapp_get_media", {"media_id": "m2"}),
        ],
    ),
]
BY_CAPA = {one.capa: one for one in MESSENGERS}


async def open_office(
    gate: Gate, messenger: Messenger, *, reads_first: bool = False, **frame: Any
) -> uuid.UUID:
    """Nora in Sales on a login of this capa. The login. `reads_first`: a mail is
    read before it is answered, where the capa asks for it."""
    world = gate.world
    await _install(gate, messenger.capa)
    conn = odoo(world.tenant, capa=messenger.capa)
    if not reads_first:
        conn.config = {**(conn.config or {}), "read_before_write": False}
    gate.tools = sorted(
        {name for name, _ in [*messenger.replies, *messenger.reads, *messenger.others]}
    )
    await gate.office(conn=conn, frame=frame)
    return await new_login(gate, messenger)


async def _install(gate: Gate, name: str) -> None:
    """The shipped capa is enabled, with what its manifest declares."""
    found = find_plugin(name)
    assert found is not None and found.manifest is not None
    tenant = gate.world.tenant
    async with gate.world.app_session(tenant) as db:
        capa = m.Capa(tenant_id=tenant, name=name, type="tool_pack")
        db.add(capa)
        await db.flush()
        version = m.CapaVersion(
            tenant_id=tenant,
            capa_id=capa.id,
            semver="1.0.0",
            manifest=found.manifest,
            artifact_hash=b"x",
        )
        db.add(version)
        await db.flush()
        capa.current_version_id = version.id
        db.add(
            m.CapaInstallation(
                tenant_id=tenant, capa_id=capa.id, version_id=version.id, status="enabled"
            )
        )


async def new_login(gate: Gate, messenger: Messenger) -> uuid.UUID:
    """A login of the organisation's, which Nora uses from now on."""
    world = gate.world
    is_oauth = bool(messenger.provider)
    if is_oauth:
        login = await oauth_row(
            world.app_session,
            world.tenant,
            owner=None,
            provider=messenger.provider,
            grant_type="client_credentials",
        )
    else:
        login = await _credential(gate, messenger.capa)
    async with world.app_session(world.tenant) as db:
        for row in await db.scalars(select(m.AgentToolAccess)):
            await db.delete(row)
        await db.flush()
        db.add(
            m.AgentToolAccess(
                tenant_id=world.tenant,
                agent_id=gate.agent.id,
                tool_key=gate.conn.name,
                mode="fixed",
                credential_id=None if is_oauth else login,
                oauth_connection_id=login if is_oauth else None,
                set_with_manage=True,
            )
        )
    return login


async def _credential(gate: Gate, capa: str) -> uuid.UUID:
    found = find_plugin(capa)
    assert found is not None and found.manifest is not None
    kind = parse_manifest(found.manifest).credential_types[0]
    async with gate.world.app_session(gate.world.tenant) as db:
        row = m.Credential(
            tenant_id=gate.world.tenant,
            name=f"{capa} {uuid.uuid4().hex[:6]}",
            credential_type=kind.name,
            field_values={
                f.key: (f.options or ["x"])[0] for f in kind.fields if f.kind != "password"
            },
            secret_refs={},
            owner_member_id=None,
        )
        db.add(row)
        await db.flush()
        row.secret_refs = {
            f.key: f"credential/{row.id}/{f.key}" for f in kind.fields if f.kind == "password"
        }
        return row.id


async def arrives(
    gate: Gate,
    messenger: Messenger,
    login: uuid.UUID,
    payload: dict[str, Any] | None = None,
    **event: Any,
) -> uuid.UUID:
    """The message comes in on `login` and starts Nora: the run a real trigger
    makes of it, at work."""
    world = gate.world
    async with world.app_session(world.tenant) as db:
        trigger = m.Trigger(
            tenant_id=world.tenant,
            agent_id=gate.agent.id,
            kind="event",
            task_text="Answer it.",
            event_source=messenger.capa,
            event_type=messenger.event,
        )
        db.add(trigger)
        await db.flush()
        trigger_id = trigger.id
    await fires(gate, trigger_id, messenger, login, payload, **event)
    async with world.app_session(world.tenant) as db:
        run = await db.scalar(
            select(m.AgentRun).where(
                m.AgentRun.context["trigger_id"].as_string() == str(trigger_id)
            )
        )
        assert run is not None
        task = m.Task(
            tenant_id=world.tenant,
            department_id=gate.agent.department_id,
            assigned_agent_id=gate.agent.id,
            title="answer it",
            state="in_progress",
        )
        db.add(task)
        await db.flush()
        run.task_id, run.state = task.id, "running"
        run.context = {**gate._bound(), **run.context}
        return run.id


async def fires(
    gate: Gate,
    trigger_id: uuid.UUID,
    messenger: Messenger,
    login: uuid.UUID,
    payload: dict[str, Any] | None = None,
    **event: Any,
) -> None:
    async with gate.world.app_session(gate.world.tenant) as db:
        row = await db.get_one(m.Trigger, trigger_id)
        conversation = event.get("conversation")
        assert await fire_trigger(
            db,
            row,
            tenant_id=gate.world.tenant,
            idempotency_key=uuid.uuid4().hex,
            event=PolledEvent(
                delivery_id=uuid.uuid4().hex,
                payload=payload or messenger.payload,
                summary="Hello",
                **event,
            ),
            login_id=login,
            conversation_login_id=login if conversation is not None else None,
        )
