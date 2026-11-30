"""The connection test for a Slack bot login: it asks Slack who the
token belongs to, posts nothing, and words a failure without the token."""

from __future__ import annotations

from types import ModuleType

import httpx
import pytest

from oc8.credentials.errors import CredentialCheckFailed

from .conftest import TOKEN, FakeSlack

pytestmark = pytest.mark.asyncio


async def test_a_good_token_passes_with_one_read_and_no_post(
    slack_credential: ModuleType, slack: FakeSlack, slack_core_api: ModuleType
) -> None:
    await slack_credential.validate_slack_bot({"token": TOKEN})

    assert [name for name, _params in slack.calls] == ["auth.test"]
    bot = await slack_core_api.check_login(slack_core_api.Client.from_fields({"token": TOKEN}))
    assert (bot.user_id, bot.name, bot.team) == ("U0BOT0001", "helper", "Acme")


async def test_a_wrong_token_is_reported_as_auth_without_the_token(
    slack_credential: ModuleType, slack: FakeSlack
) -> None:
    with pytest.raises(CredentialCheckFailed) as failed:
        await slack_credential.validate_slack_bot({"token": "xoxb-wrong-token-value"})

    assert failed.value.reason == "auth"
    assert failed.value.detail is not None and "refused the bot token" in failed.value.detail
    assert "xoxb-wrong-token-value" not in failed.value.detail


async def test_an_empty_token_is_refused_before_any_call(
    slack_credential: ModuleType, slack: FakeSlack
) -> None:
    with pytest.raises(CredentialCheckFailed, match="No bot token"):
        await slack_credential.validate_slack_bot({"token": "  "})
    assert slack.requests == []


async def test_a_token_that_is_not_a_bots_is_named_before_any_call(
    slack_credential: ModuleType, slack: FakeSlack
) -> None:
    with pytest.raises(CredentialCheckFailed, match="starts with xoxb-") as failed:
        await slack_credential.validate_slack_bot({"token": "xoxp-a-users-token"})
    assert failed.value.reason == "auth" and slack.requests == []


async def test_a_missing_scope_is_named(slack_credential: ModuleType, slack: FakeSlack) -> None:
    slack.script(
        "auth.test",
        httpx.Response(200, json={"ok": False, "error": "missing_scope", "needed": "users:read"}),
    )
    with pytest.raises(CredentialCheckFailed, match="add users:read"):
        await slack_credential.validate_slack_bot({"token": TOKEN})


async def test_slack_being_down_is_unreachable_not_a_bad_token(
    slack_credential: ModuleType,
    slack: FakeSlack,
    slack_core_api: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def down(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    monkeypatch.setattr(slack_core_api, "transport", httpx.MockTransport(down))

    with pytest.raises(CredentialCheckFailed) as failed:
        await slack_credential.validate_slack_bot({"token": TOKEN})
    assert failed.value.reason == "unreachable"
