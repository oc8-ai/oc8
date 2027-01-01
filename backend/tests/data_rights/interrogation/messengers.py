"""The three messengers: their shipped channels, and platforms that only listen."""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import re
import sys
import uuid
from collections.abc import Mapping
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any, Final

import httpx

from oc8 import models as m
from oc8.capas.discovery import find_plugin
from oc8.channels.binding import issue_code, redeem_code
from tests.data_rights.interrogation.world import Org

SERVICE: Final = "https://smba.trafficmanager.net/emea/"
SECRET: Final = "a-secret-of-the-platform"
#: The messengers with groups, and what of their channel tells one from a direct chat.
_GROUPS: Final = {"telegram": ("_is_private",), "teams": ("_is_personal", "_reaches_one_person")}
_GROUP: Final = "19:everybody@thread.v2"


class Messenger:
    def __init__(self, name: str, capa: str, account: str, config: Mapping[str, str]) -> None:
        self.name, self.capa, self.account = name, capa, account
        self.config = {"bot_token": "t", "max_classification": "restricted", **config}
        self.sent: list[str] = []
        self.has_groups = name in _GROUPS
        self.module: Any = None

    async def connect(self, o: Org, who: str, *, group: bool = False) -> None:
        """`who`'s account on it is linked, and what it is sent, they read. `group`: the
        link is one from before it was looked at where the code was written."""
        self.sent = []
        module = self.module = _shipped(self.capa)
        account = self.account
        if group and self.name == "teams":
            account = json.dumps({**TEAMS_ACCOUNT, "conversationId": _GROUP}, sort_keys=True)
        impl = module.build(self.config)

        async def channels(_db: Any, *, tenant_id: Any) -> dict[str, Any]:
            return {self.name: impl}

        def answers(request: httpx.Request) -> httpx.Response:
            text = request.content.decode()
            self.sent.append(text)
            o.shown.append((f"{self.name} was sent", json.dumps(json.loads(text))))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}, "id": "1"})

        real = httpx.AsyncClient

        def client(*_a: Any, **_kw: Any) -> httpx.AsyncClient:
            return real(transport=httpx.MockTransport(answers))

        async def verified(_token: str, *, app_id: str) -> dict[str, Any]:
            return {"serviceurl": SERVICE}

        async def token(_self: Any) -> str:
            return "t"

        patch = o.monkeypatch.setattr
        patch("oc8.channels.registry.channels_for_tenant", channels)
        patch("oc8.api.v1.channels.channels_for_tenant", channels)
        patch(module, "httpx", _Only(client))
        if self.name == "teams":
            patch(module, "_verify_activity_jwt", verified)
            patch(module.TeamsChannel, "_access_token", token)
        async with o.db() as db:
            member = await db.get_one(m.OrgMember, o.people[who])
            # Signed in, as whoever asks for a code is: the role of a sign-in counts for a while
            # after it (`authz.off_request`), and the code only of who may talk to Oscar.
            member.last_seen_at = dt.datetime.now(dt.UTC)
            row = await issue_code(
                db,
                tenant_id=o.tenant,
                user_id=member.subject_uuid,
                channel=self.name,
                member_id=member.id,
            )
            assert row.code is not None
            await redeem_code(
                db,
                tenant_id=o.tenant,
                channel=self.name,
                code=row.code,
                external_id=account,
            )

    async def writes(self, o: Org, text: str, *, group: bool = False) -> None:
        update = self._update(text)
        if group and self.name == "telegram":
            update["message"]["chat"] = {"id": -100, "type": "group"}
        elif group:
            update["conversation"] = {"id": _GROUP, "conversationType": "groupChat"}
        await self._receives(o, update)

    def takes_groups_for_direct(self, o: Org) -> None:
        for name in _GROUPS[self.name]:
            o.monkeypatch.setattr(self.module, name, lambda *_: True)

    async def presses(self, o: Org, card: Any, answer: str) -> None:
        """The button of a card, by what the messenger was given for it."""
        # Telegram has little room for what a button sends back.
        named = uuid.UUID(str(card)).hex if self.name == "telegram" else card
        # With the mark it was sent with: without one the answer counts for no card with options.
        button = re.search(rf"{re.escape(f'{named}:{answer}')}:[A-Z2-7]+", "".join(self.sent))
        assert button is not None, f"no such button: {self.sent}"
        await self._receives(o, self._pressed(button[0]))

    async def _receives(self, o: Org, update: dict[str, Any]) -> None:
        raw = json.dumps(update).encode()
        signed = "sha256=" + hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()
        r = await o.client.post(
            f"/api/v1/channels/{self.name}/webhook/{o.tenant}",
            content=raw,
            headers={
                "X-Telegram-Bot-Api-Secret-Token": SECRET,
                "X-Hub-Signature-256": signed,
                "Authorization": "Bearer signed-by-the-platform",
                "Content-Type": "application/json",
            },
        )
        assert r.status_code == 200, r.text

    def _update(self, text: str) -> dict[str, Any]:
        if self.name == "telegram":
            who = {"id": int(self.account)}
            chat = {**who, "type": "private"}
            return {"update_id": 1, "message": {"from": who, "chat": chat, "text": text}}
        if self.name == "whatsapp":
            message = {"from": self.account, "id": "wamid.1", "text": {"body": text}}
            value = {"metadata": {"phone_number_id": "42"}, "messages": [message]}
            return {"entry": [{"changes": [{"value": value}]}]}
        return {**ACTIVITY, "text": text}

    def _pressed(self, button: str) -> dict[str, Any]:
        if self.name == "telegram":
            who = {"id": int(self.account)}
            shown = {"message_id": 1, "chat": {**who, "type": "private"}}
            pressed = {"id": "1", "from": who, "message": shown, "data": button}
            return {"update_id": 2, "callback_query": pressed}
        if self.name == "whatsapp":
            reply = {"type": "button_reply", "button_reply": {"id": button}}
            message = {"from": self.account, "id": "wamid.2", "interactive": reply}
            value = {"metadata": {"phone_number_id": "42"}, "messages": [message]}
            return {"entry": [{"changes": [{"value": value}]}]}
        return {**ACTIVITY, "value": {"payload": button}}


def _shipped(capa: str) -> Any:
    """The capa's own channel, loaded beside the other capas' of that name."""
    found = find_plugin(capa)
    assert found is not None
    spec = spec_from_file_location(f"{capa}_channel", Path(found.path) / "channel" / "channel.py")
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class _Only:
    """`httpx` with another client."""

    def __init__(self, client: Any) -> None:
        self.AsyncClient = client

    def __getattr__(self, name: str) -> Any:
        return getattr(httpx, name)


ACTIVITY: Final[dict[str, Any]] = {
    "type": "message",
    "serviceUrl": SERVICE,
    "channelId": "msteams",
    "conversation": {"id": "a:c1", "conversationType": "personal"},
    "recipient": {"id": "b1"},
    "from": {"id": "u1"},
}
TEAMS_ACCOUNT = {
    "serviceUrl": SERVICE,
    "channelId": "msteams",
    "conversationId": "a:c1",
    "botId": "b1",
    "userId": "u1",
}

MESSENGERS: Final = (
    Messenger("telegram", "telegram_approvals", "77", {"webhook_secret": SECRET}),
    Messenger(
        "teams",
        "teams_approvals",
        json.dumps(TEAMS_ACCOUNT, sort_keys=True),
        {"app_id": "a", "tenant_id": "t"},
    ),
    Messenger(
        "whatsapp",
        "whatsapp_approvals",
        "491701112233",
        {"app_secret": SECRET, "phone_number_id": "42", "verify_token": "v"},
    ),
)
