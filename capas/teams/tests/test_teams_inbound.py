"""The webhook source: what core calls with a pushed Bot Framework activity.

`verify` must fail closed on every forgery; `route` names the app id the
call claims without trusting it; `parse` keeps the conversation references
and yields one event for a new message to the bot, and none for the bot's
own message, another bot's, an edit or another tenant's."""

from __future__ import annotations

import json
import time
import tomllib
import uuid
from pathlib import Path
from types import ModuleType
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from oc8.data_rights.conversation import message_values

from .conftest import (
    ANN,
    ANN_OBJECT,
    APP_ID,
    BOB,
    BOT,
    CHANNEL,
    CHAT,
    FIELDS,
    GROUP,
    ORG,
    PERSONAL,
    SECRET,
    SERVICE_URL,
    TEAM_THREAD,
    TENANT,
    FakeMicrosoft,
    MemoryReferences,
    Signer,
    activity,
    body,
    mention,
)

pytestmark = pytest.mark.asyncio


# --- verify ------------------------------------------------------------------


async def test_a_signed_activity_for_the_login_verifies(
    signer: Signer, teams_source: ModuleType
) -> None:
    assert await teams_source.verify(signer.headers(), body(activity()), dict(FIELDS)) is True


@pytest.mark.parametrize(
    ("token_args", "why"),
    [
        ({"audience": "22222222-2222-3333-4444-555555555555"}, "another app's token"),
        ({"issuer": "https://evil.example.com"}, "another issuer"),
        ({"expires_in": -3600}, "expired"),
        ({"service_url": "https://smba.trafficmanager.net/emea/"}, "claim is another serviceUrl"),
        ({"service_url": None}, "no serviceUrl claim"),
    ],
)
async def test_a_forged_or_stale_token_fails_closed(
    signer: Signer, teams_source: ModuleType, token_args: dict[str, Any], why: str
) -> None:
    got = await teams_source.verify(signer.headers(**token_args), body(activity()), dict(FIELDS))
    assert got is False, why


def _bot_framework_token(signer: Signer, claims: dict[str, Any]) -> dict[str, str]:
    token = jwt.encode(claims, signer.key, algorithm="RS256", headers={"kid": signer.kid})
    return {"authorization": f"Bearer {token}"}


def _real_shape_claims(**extra: Any) -> dict[str, Any]:
    """A token as the Bot Framework sends it: `serviceurl` lowercase, with
    `nbf` and `exp`, no `iat` needed."""
    now = int(time.time())
    return {
        "serviceurl": SERVICE_URL,
        "nbf": now - 5,
        "exp": now + 3600,
        "iss": "https://api.botframework.com",
        "aud": APP_ID,
        **extra,
    }


async def test_a_token_of_the_bot_framework_s_own_shape_verifies(
    signer: Signer, teams_source: ModuleType
) -> None:
    headers = _bot_framework_token(signer, _real_shape_claims())
    assert await teams_source.verify(headers, body(activity()), dict(FIELDS)) is True


async def test_a_camel_case_service_url_claim_alone_is_refused(
    signer: Signer, teams_source: ModuleType
) -> None:
    """The Bot Framework signs `serviceurl`; a token naming only `serviceUrl`
    is not one of its tokens."""
    claims = _real_shape_claims(serviceUrl=SERVICE_URL)
    del claims["serviceurl"]
    headers = _bot_framework_token(signer, claims)
    assert await teams_source.verify(headers, body(activity()), dict(FIELDS)) is False


async def test_a_token_signed_by_another_key_fails_closed(
    signer: Signer, teams_source: ModuleType
) -> None:
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    got = await teams_source.verify(signer.headers(key=other), body(activity()), dict(FIELDS))
    assert got is False


@pytest.mark.parametrize(
    "service_url",
    [
        "https://evil.example.com/",
        "http://smba.trafficmanager.net/teams/",
        "https://smba.trafficmanager.net.evil.example.com/",
        "https://smba.trafficmanager.net:8443/teams/",
        "https://webchat.botframework.com/",
        "https://directline.botframework.com/",
        "https://europe.directline.botframework.com/",
    ],
)
async def test_a_service_url_off_the_allow_list_fails_even_when_the_token_names_it(
    signer: Signer, teams_source: ModuleType, service_url: str
) -> None:
    """The bot later sends its own token to serviceUrl: a signed token that
    names a foreign host must still not get through."""
    got = await teams_source.verify(
        signer.headers(service_url=service_url),
        body(activity(serviceUrl=service_url)),
        dict(FIELDS),
    )
    assert got is False


@pytest.mark.parametrize("channel", ["webchat", "directline", "emulator", "MSTeams", None])
async def test_an_activity_from_another_channel_than_teams_fails(
    signer: Signer, teams_source: ModuleType, channel: str | None
) -> None:
    """The same bot registration answers Web Chat and Direct Line too; only
    Teams may start a run."""
    value = activity(channelId=channel)
    if channel is None:
        del value["channelId"]
    assert await teams_source.verify(signer.headers(), body(value), dict(FIELDS)) is False


async def test_a_body_for_another_bot_or_without_a_token_fails(
    signer: Signer, teams_source: ModuleType
) -> None:
    other_bot = activity(recipient={"id": "28:someone-else"})
    assert await teams_source.verify(signer.headers(), body(other_bot), dict(FIELDS)) is False
    assert await teams_source.verify({}, body(activity()), dict(FIELDS)) is False
    assert await teams_source.verify(signer.headers(), b"not json", dict(FIELDS)) is False
    no_app = {**FIELDS, "app_id": ""}
    assert await teams_source.verify(signer.headers(), body(activity()), no_app) is False


async def test_the_verifier_uses_the_bot_framework_constants(teams_source: ModuleType) -> None:
    verifier = teams_source.VERIFIER
    assert verifier.jwks_url == "https://login.botframework.com/v1/.well-known/keys"
    assert tuple(verifier.issuers) == ("https://api.botframework.com",)
    assert tuple(verifier.algorithms) == ("RS256",)
    assert verifier.leeway == 300
    assert verifier.fetch_timeout_s == 5
    # Cached keys stay usable for 6 hours when the key endpoint is down, as
    # for teams_approvals; core's default (0) would fail closed at once.
    assert verifier.stale_grace_s == 6 * 3600


# --- route -------------------------------------------------------------------


async def test_a_login_keeping_the_app_id_in_upper_case_verifies_and_routes(
    signer: Signer, teams_source: ModuleType
) -> None:
    """Azure shows the App ID in lowercase, a person may paste it in upper
    case: both are the same bot."""
    shouting = {**FIELDS, "app_id": APP_ID.upper()}
    assert await teams_source.verify(signer.headers(), body(activity()), shouting) is True
    upper = signer.headers(audience=APP_ID.upper())
    assert teams_source.route(upper, b"{}") == APP_ID


async def test_route_reads_the_claimed_app_id_without_verifying(
    signer: Signer, teams_source: ModuleType
) -> None:
    forged = signer.token(key=rsa.generate_private_key(public_exponent=65537, key_size=2048))
    assert teams_source.route({"authorization": f"Bearer {forged}"}, b"{}") == APP_ID
    # No token: the body's recipient (28:<app id>) names the bot.
    assert teams_source.route({}, body(activity())) == APP_ID
    assert teams_source.route({}, body(activity(recipient={"id": "29:user"}))) is None
    assert teams_source.route({}, b"garbage") is None
    assert teams_source.ROUTING_FIELD == "app_id"


# --- parse -------------------------------------------------------------------


def without_a_value(payload: dict[str, Any]) -> set[str]:
    """The fields a call of the run is compared with (`plugin.toml`,
    `[plugin.triggers.conversation]`) that this event says nothing in."""
    manifest = tomllib.loads((Path(__file__).parents[1] / "plugin.toml").read_text())
    [trigger] = manifest["plugin"]["triggers"]
    fields = trigger["conversation"]["fields"]
    return {name for name in fields if not message_values(payload, name)}


async def _parse(source: ModuleType, value: dict[str, Any]) -> list[Any]:
    events: list[Any] = await source.parse(body(value), dict(FIELDS), tenant_id=ORG)
    return events


async def test_a_channel_mention_is_one_event_without_the_bot_mention(
    teams_source: ModuleType, stored: MemoryReferences
) -> None:
    (event,) = await _parse(teams_source, activity(**mention()))
    payload = event.payload
    assert event.delivery_id == f"{CHANNEL}:1700000000123"
    assert payload["text"] == "can you help?"
    assert payload["mentions_bot"] is True
    assert payload["is_dm"] is False
    assert payload["conversation_id"] == f"{CHANNEL};messageid=1700000000123"
    assert (payload["team_id"], payload["channel_id"]) == (GROUP, CHANNEL)
    assert without_a_value(payload) == {"chat_id"}
    assert (payload["author_id"], payload["author_object_id"]) == (ANN, ANN_OBJECT)
    assert "Helper" not in payload["text"]
    assert "teams_reply" in event.summary
    assert "> can you help?" in event.summary


async def test_a_mention_of_somebody_else_stays_in_the_text(
    teams_source: ModuleType, stored: MemoryReferences
) -> None:
    value = activity(
        text="<at>Helper</at> ask <at>Bob</at>",
        entities=[
            {"type": "mention", "text": "<at>Helper</at>", "mentioned": {"id": BOT}},
            {"type": "mention", "text": "<at>Bob</at>", "mentioned": {"id": BOB}},
        ],
    )
    (event,) = await _parse(teams_source, value)
    assert event.payload["text"] == "ask Bob"


async def test_a_direct_message_is_an_event_for_the_dm_setting(
    teams_source: ModuleType, stored: MemoryReferences
) -> None:
    (event,) = await _parse(teams_source, activity("personal", text="hi there"))
    assert event.payload["is_dm"] is True
    assert event.payload["conversation_id"] == PERSONAL
    assert event.payload["text"] == "hi there"
    assert "Direct message" in event.summary
    assert event.delivery_id == f"{PERSONAL}:1700000000123"
    # The message id handed to the agent is a key only this login could
    # mint: the one message the bridge lets it answer in this 1:1 chat.
    key = event.payload["message_id"]
    assert key.startswith("1700000000123~") and key in event.summary
    assert event.payload["activity_id"] == "1700000000123"
    api = teams_source.api
    assert api.check_reply_ref(SECRET, APP_ID, PERSONAL, key, time.time()) == "1700000000123"
    # A 1:1 conversation names a person: it is not kept.
    assert stored.held.get(teams_source.login_key(FIELDS, ORG), {}) == {}


async def test_a_mention_written_as_text_without_an_entity_is_no_mention(
    teams_source: ModuleType, stored: MemoryReferences
) -> None:
    """Anyone can type <at>Helper</at>; only Teams' mention entity counts."""
    (event,) = await _parse(teams_source, activity(text="<at>Helper</at> please run"))
    assert event.payload["mentions_bot"] is False
    assert event.payload["text"] == "Helper please run"
    watching = {"channels": [CHANNEL], "only_mentions": "true"}
    assert teams_source.api.match(watching, event.payload) is False


async def test_a_group_chat_mention_is_an_event(
    teams_source: ModuleType, stored: MemoryReferences
) -> None:
    (event,) = await _parse(teams_source, activity("groupChat", **mention("<at>Helper</at> hi")))
    assert (event.payload["chat_id"], event.payload["mentions_bot"]) == (CHAT, True)
    assert event.payload["conversation_type"] == "groupChat"
    channels_only = {"team_id", "channel_id"}
    assert without_a_value(event.payload) - {"thread_id"} == channels_only


@pytest.mark.parametrize(
    ("overrides", "why"),
    [
        ({"from": {"id": BOT, "name": "Helper"}}, "the bot's own message"),
        ({"from": {"id": "28:another-bot", "name": "Other"}}, "another bot"),
        ({"from": {"id": "29:x", "role": "bot"}}, "a sender marked as a bot"),
        ({"type": "messageUpdate"}, "an edit"),
        ({"type": "messageReaction"}, "a reaction"),
        ({"text": "   "}, "nothing to read"),
        (
            {"channelData": {"tenant": {"id": "ffffffff-0000-0000-0000-000000000000"}}},
            "another tenant",
        ),
        ({"recipient": {"id": "28:someone-else"}}, "another bot's message"),
    ],
)
async def test_what_is_not_a_new_message_for_the_agent_is_no_event(
    teams_source: ModuleType, stored: MemoryReferences, overrides: dict[str, Any], why: str
) -> None:
    value = activity("personal", **overrides)
    if "tenant" in json.dumps(overrides):
        value["conversation"]["tenantId"] = overrides["channelData"]["tenant"]["id"]
    assert await _parse(teams_source, value) == [], why


async def test_parse_of_garbage_is_no_event(
    teams_source: ModuleType, stored: MemoryReferences
) -> None:
    assert await teams_source.parse(b"[1,2]", dict(FIELDS), tenant_id=ORG) == []
    assert await teams_source.parse(b"{", dict(FIELDS), tenant_id=ORG) == []


# --- conversation references ---------------------------------------------------


async def test_a_message_keeps_its_team_channel_and_service_url(
    teams_source: ModuleType, stored: MemoryReferences
) -> None:
    await _parse(teams_source, activity(**mention()))
    refs = {
        f"{r['kind']}:{r['id']}": r for r in await stored.load(teams_source.login_key(FIELDS, ORG))
    }
    assert refs[f"team:{TEAM_THREAD}"]["group_id"] == GROUP
    channel = refs[f"channel:{CHANNEL}"]
    assert channel["service_url"] == SERVICE_URL
    assert channel["tenant_id"] == TENANT
    assert (channel["team_id"], channel["name"]) == (TEAM_THREAD, "Support")
    # Never what a message says.
    assert "help" not in json.dumps(list(refs.values()))


async def test_installation_and_conversation_updates_record_and_forget(
    teams_source: ModuleType, stored: MemoryReferences
) -> None:
    team = {"id": TEAM_THREAD, "name": "Support team", "aadGroupId": GROUP}
    added = {
        "type": "installationUpdate",
        "action": "add",
        "id": "f:1",
        "serviceUrl": SERVICE_URL,
        "from": {"id": ANN},
        "recipient": {"id": BOT},
        "conversation": {"id": TEAM_THREAD, "conversationType": "channel", "tenantId": TENANT},
        "channelData": {"tenant": {"id": TENANT}, "team": team},
    }
    assert await _parse(teams_source, added) == []
    created = {
        **added,
        "type": "conversationUpdate",
        "channelData": {
            "tenant": {"id": TENANT},
            "team": team,
            "eventType": "channelCreated",
            "channel": {"id": "19:sales@thread.tacv2", "name": "Sales"},
        },
    }
    await _parse(teams_source, created)
    chat = activity("groupChat", type="installationUpdate", action="add", text="")
    await _parse(teams_source, chat)
    key = teams_source.login_key(FIELDS, ORG)
    kinds = sorted(f"{r['kind']}:{r['id']}" for r in await stored.load(key))
    assert kinds == ["channel:19:sales@thread.tacv2", f"chat:{CHAT}", f"team:{TEAM_THREAD}"]

    removed = {**added, "action": "remove"}
    await _parse(teams_source, removed)
    left = sorted(f"{r['kind']}:{r['id']}" for r in await stored.load(key))
    assert f"team:{TEAM_THREAD}" not in left


async def test_another_tenants_activity_keeps_nothing(
    teams_source: ModuleType, stored: MemoryReferences
) -> None:
    value = activity(**mention())
    value["channelData"]["tenant"]["id"] = "ffffffff-0000-0000-0000-000000000000"
    value["conversation"]["tenantId"] = "ffffffff-0000-0000-0000-000000000000"
    assert await _parse(teams_source, value) == []
    assert stored.held == {}


async def test_a_store_that_fails_does_not_lose_the_event(
    teams_source: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Broken:
        async def update(self, *_a: Any) -> None:
            raise ConnectionError("redis down")

    monkeypatch.setattr(teams_source, "references", Broken())
    assert len(await _parse(teams_source, activity(**mention()))) == 1


async def test_an_activity_for_another_entra_tenant_is_dropped_with_a_warning(
    teams_source: ModuleType, stored: MemoryReferences, caplog: pytest.LogCaptureFixture
) -> None:
    value = activity(**mention())
    value["channelData"]["tenant"]["id"] = "bbbbbbbb-bbbb-cccc-dddd-eeeeeeeeeeee"
    value["conversation"]["tenantId"] = "bbbbbbbb-bbbb-cccc-dddd-eeeeeeeeeeee"
    with caplog.at_level("WARNING"):
        assert await _parse(teams_source, value) == []
    assert [r for r in caplog.records if "another Entra tenant" in r.getMessage()]
    assert stored.held == {}


async def test_references_are_kept_per_organisation(
    teams_source: ModuleType, stored: MemoryReferences, microsoft: FakeMicrosoft
) -> None:
    """Two organisations registering the same bot never see each other's
    channels; without an organisation nothing is kept or offered."""
    other = uuid.uuid4()
    await _parse(teams_source, activity(**mention()))
    assert teams_source.login_key(FIELDS, ORG) != teams_source.login_key(FIELDS, other)
    assert await teams_source.channel_options(dict(FIELDS), tenant_id=other) == []
    assert await teams_source.channel_options(dict(FIELDS)) == []
    before = dict(stored.held)
    await teams_source.parse(body(activity("groupChat", **mention())), dict(FIELDS))
    assert stored.held == before


async def test_channel_choices_come_from_the_references_after_the_login_proves_itself(
    teams_source: ModuleType, stored: MemoryReferences, microsoft: FakeMicrosoft
) -> None:
    await _parse(teams_source, activity(**mention()))
    await _parse(teams_source, activity("groupChat", **mention()))
    options = await teams_source.channel_options(dict(FIELDS), tenant_id=ORG)
    assert options == [
        {"value": CHAT, "label": "Group chat: Project"},
        {"value": CHANNEL, "label": "Support team / Support"},
    ]
    assert microsoft.scopes == ["https://api.botframework.com/.default"]
    # A login that copies the app id without the secret sees nothing.
    with pytest.raises(teams_source.api.TeamsError):
        await teams_source.channel_options({**FIELDS, "app_password": "wrong"}, tenant_id=ORG)
    assert SECRET not in json.dumps(options)


# --- match and check -----------------------------------------------------------


async def test_match_follows_the_trigger_settings(
    teams_source: ModuleType, stored: MemoryReferences
) -> None:
    match = teams_source.api.match
    (mentioned,) = await _parse(teams_source, activity(**mention()))
    (plain,) = await _parse(teams_source, activity(text="just chatting", id="1700000000999"))
    (direct,) = await _parse(teams_source, activity("personal", text="hi"))
    watching = {"channels": [CHANNEL], "only_mentions": "true", "direct_messages": "true"}
    assert match(watching, mentioned.payload) is True
    assert match(watching, plain.payload) is False
    assert match({**watching, "only_mentions": "false"}, plain.payload) is True
    assert match({**watching, "channels": []}, mentioned.payload) is False
    assert match(watching, direct.payload) is True
    assert match({**watching, "direct_messages": "false"}, direct.payload) is False
    assert match({**watching, "contains": "HELP"}, mentioned.payload) is True
    assert match({**watching, "contains": "invoice"}, mentioned.payload) is False
    assert match({**watching, "ignore_from": [ANN]}, mentioned.payload) is False
    assert match({**watching, "ignore_from": [ANN_OBJECT]}, mentioned.payload) is False
    assert teams_source.api.check({"channels": [], "direct_messages": "false"}) is not None
    assert teams_source.api.check({"channels": [CHANNEL]}) is None
