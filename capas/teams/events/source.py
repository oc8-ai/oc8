"""The `teams.message_received` event: Teams pushes every activity to the
bot's messaging endpoint, core's webhook for this capa
(`POST /api/v1/events/teams/webhook/{organisation id}`, `oc8.events.webhooks`),
and core starts the agents that listen on the login the call was signed for.

Runs in the core process. Everything that knows Teams lives in
`mcp_bridge/api.py`, which is loaded here by its path under a name of its
own (`_load_api`): importing it as `mcp_bridge.api` would leave the generic
name `mcp_bridge` cached in the core process, where another capa's bridge
package of the same name could be handed ours (see `oc8.capas.loader`).

The call, in core's order:

* `route` reads the app id the call claims to be for -- the unverified
  token's `aud`, else the body's `recipient.id` -- so core verifies only the
  login with that `app_id` (`routing_field`), and an organisation under a
  flood of forged calls still lets the real ones through.
* `verify` checks the Bot Framework token with core's signed-bearer verifier
  (keys from login.botframework.com, issuer api.botframework.com, audience
  the login's app id, 5 minutes of clock skew as Microsoft allows), then that
  the token's `serviceurl` claim is the body's and that it is
  the Teams Connector host (`api.SERVICE_HOSTS`), and that the activity
  comes from the Teams channel (`channelId == "msteams"`): the same bot can
  be reached through Web Chat or Direct Line, which must not start runs.
  Anything it cannot check fails closed.
* `parse` is quick (Bot Framework wants an answer within about 15 seconds,
  and core takes the event in before it answers): it keeps the conversation
  references the activity tells about and returns at most one event.

Conversation references. Every verified activity -- a message, the bot
being added to a team or chat (`installationUpdate`, `conversationUpdate`),
a channel created or renamed -- says where the bot is. They are kept per
login in core's Redis (`RedisReferences`): ids, names and the service URL of
teams, channels and group chats -- never a 1:1 conversation, which names a
person, and never what a message says. The trigger's `channels` choices come from them.
The bridge cannot read them (it runs with the login's values only), so it
posts through the global service URL and lists through Graph.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import sys
import time
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any, Final, Protocol

from oc8.events.sources import PolledEvent
from oc8.net.signed_bearer import (
    SignedBearerRejected,
    SignedBearerVerifier,
    bearer_token,
    unverified_claims,
)

logger = logging.getLogger("oc8.plugin.teams.events")
#: Swapped by the tests.
clock = time.time

EVENT_TYPE = "teams.message_received"
CREDENTIAL_TYPE = "teams_agent_bot"
ROUTING_FIELD = "app_id"
#: The Bot Framework channel id of Microsoft Teams; every other channel of
#: the same bot (Web Chat, Direct Line, ...) is refused.
TEAMS_CHANNEL = "msteams"
_MODULE = "oc8_capa_teams_api"

# The Bot Framework's own constants: the same JWKS URL as teams_approvals,
# so both share core's key cache and refresh budget.
JWKS_URL = "https://login.botframework.com/v1/.well-known/keys"
ISSUER = "https://api.botframework.com"
#: Microsoft's documented clock skew for Bot Framework tokens.
LEEWAY_SECONDS = 300
#: Below core's 10 s budget for `verify`, so a slow key endpoint is a clean
#: refusal rather than core's timeout.
FETCH_TIMEOUT_SECONDS = 5
#: Past the cache lifetime, keep verifying with the cached keys for this long
#: if login.botframework.com is unreachable or answers 5xx (never after a 4xx
#: or a malformed answer), as teams_approvals does.
STALE_KEYS_GRACE_SECONDS = 6 * 3600

#: The claim the Bot Framework signs the activity's service URL in
#: (botframework-connector: `SERVICE_URL_CLAIM = "serviceurl"`), all lowercase.
SERVICE_URL_CLAIM: Final = "serviceurl"

VERIFIER = SignedBearerVerifier(
    jwks_url=JWKS_URL,
    issuers=(ISSUER,),
    algorithms=("RS256",),
    leeway=LEEWAY_SECONDS,
    fetch_timeout_s=FETCH_TIMEOUT_SECONDS,
    stale_grace_s=STALE_KEYS_GRACE_SECONDS,
)

#: The most conversation references kept per login; past it the longest
#: unseen are dropped.
MAX_REFERENCES = 500
#: A reference that did not change has its last-seen time written again at
#: most this often.
SEEN_REFRESH_SECONDS = 24 * 3600
#: A login's references are forgotten this long after the last activity.
REFERENCES_TTL_SECONDS = 180 * 24 * 3600


def _load_api() -> ModuleType:
    loaded = sys.modules.get(_MODULE)
    if loaded is not None:
        return loaded
    path = Path(__file__).resolve().parents[1] / "mcp_bridge" / "api.py"
    spec = importlib.util.spec_from_file_location(_MODULE, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[_MODULE]
        raise
    return module


api = _load_api()


# --- conversation references ----------------------------------------------------


class References(Protocol):
    async def update(
        self, login: str, keep: Sequence[dict[str, Any]], forget: Sequence[str]
    ) -> None: ...

    async def load(self, login: str) -> list[dict[str, Any]]: ...


def login_key(fields: Mapping[str, str], organisation: object) -> str:
    """Whose references: the oc8 organisation's bot (app id) in its Entra
    tenant. The organisation is part of the key, so two organisations that
    register the same app id never share references. No secret in it, so a
    rotated client secret keeps them; reading them back is gated on the
    login proving it holds a working secret (`channel_options`)."""
    app = str(fields.get("app_id") or "").strip().lower()
    tenant = str(fields.get("tenant_id") or "").strip().lower()
    org = str(organisation).strip().lower()
    return hashlib.sha256(f"{org}:{app}:{tenant}".encode()).hexdigest()[:40]


class RedisReferences:
    """References in core's Redis, per login: a hash (field `kind:id`, value
    the reference as JSON) and a sorted set of when each was last seen.
    Past `MAX_REFERENCES` the longest unseen ones are dropped. A reference
    is written only when it changed (or its last-seen time is a day old), so
    the usual message costs two reads. One client for the process, with a
    short socket timeout: a Redis that hangs must not hold up taking an
    event in."""

    prefix = "oc8:capa:teams:refs:"

    def __init__(self) -> None:
        self._redis: Any = None

    def _client(self) -> Any:
        if self._redis is None:
            import redis.asyncio as redis

            from oc8.config import get_settings

            self._redis = redis.from_url(
                get_settings().redis_url,
                decode_responses=True,
                socket_timeout=0.5,
                socket_connect_timeout=0.5,
            )
        return self._redis

    async def update(
        self, login: str, keep: Sequence[dict[str, Any]], forget: Sequence[str]
    ) -> None:
        client = self._client()
        key = self.prefix + login
        seen = key + ":seen"
        if forget:
            await client.hdel(key, *forget)
            await client.zrem(seen, *forget)
        if not keep:
            return
        values = {api.reference_key(r): json.dumps(r, sort_keys=True) for r in keep}
        fields = list(values)
        held = await client.hmget(key, fields)
        last = await client.zmscore(seen, fields)
        now = clock()
        changed = {f: values[f] for f, old in zip(fields, held, strict=True) if old != values[f]}
        touched = {
            f
            for f, at in zip(fields, last, strict=True)
            if f in changed or at is None or now - float(at) > SEEN_REFRESH_SECONDS
        }
        if not touched:
            return
        if changed:
            await client.hset(key, mapping=changed)
        await client.zadd(seen, {f: now for f in touched})
        await client.expire(key, REFERENCES_TTL_SECONDS)
        await client.expire(seen, REFERENCES_TTL_SECONDS)
        excess = int(await client.zcard(seen)) - MAX_REFERENCES
        if excess > 0:
            oldest = list(await client.zrange(seen, 0, excess - 1))
            await client.hdel(key, *oldest)
            await client.zrem(seen, *oldest)

    async def load(self, login: str) -> list[dict[str, Any]]:
        raw = await self._client().hgetall(self.prefix + login)
        out: list[dict[str, Any]] = []
        for value in raw.values():
            try:
                ref = json.loads(value)
            except ValueError:
                continue
            if isinstance(ref, dict):
                out.append(ref)
        return out


#: Swapped for an in-memory store by the tests.
references: References = RedisReferences()


# --- the call ---------------------------------------------------------------------


def _activity(body: bytes) -> dict[str, Any] | None:
    try:
        activity = json.loads(body)
    except ValueError:
        return None
    return activity if isinstance(activity, dict) else None


def route(headers: Mapping[str, str], body: bytes) -> str | None:
    """The app id the call CLAIMS to be for, unverified: the bearer token's
    `aud`, else the body's recipient (`28:<app id>`). Never used to decide
    anything; core then verifies only the login with that app id."""
    token = bearer_token(headers)
    claims = unverified_claims(token) if token else None
    aud = claims.get("aud") if claims else None
    if isinstance(aud, str) and aud:
        return aud.lower()
    activity = _activity(body)
    recipient = str(((activity or {}).get("recipient") or {}).get("id") or "")
    if recipient.startswith("28:") and len(recipient) > 3:
        return recipient[3:].lower()
    return None


async def verify(headers: Mapping[str, str], body: bytes, credential: dict[str, str]) -> bool:
    """Whether the Bot Framework signed this call for the login's app id.
    Fails closed on anything it cannot check."""
    token = bearer_token(headers)
    app_id = str(credential.get("app_id") or "").strip()
    if not token or not app_id:
        return False
    activity = _activity(body)
    if activity is None:
        return False
    if activity.get("channelId") != TEAMS_CHANNEL:
        return False
    service_url = activity.get("serviceUrl")
    if not isinstance(service_url, str) or not api.allowed_service_url(service_url):
        return False
    recipient = str((activity.get("recipient") or {}).get("id") or "")
    if recipient and recipient.lower() != f"28:{app_id}".lower():
        return False
    try:
        # A GUID: the login may keep it in another case than the token's.
        claims = await VERIFIER.verify(
            token, audience=sorted({app_id, app_id.lower(), app_id.upper()})
        )
    except SignedBearerRejected as exc:
        logger.info("rejected a Bot Framework token: %s", type(exc).__name__)
        return False
    # The token signs none of the body: the serviceUrl the bot will post to
    # must be the one the token itself names, in the claim the Bot Framework
    # signs it as: lowercase `serviceurl`, nothing else.
    return claims.get(SERVICE_URL_CLAIM) == service_url


async def parse(
    body: bytes, credential: dict[str, str], *, tenant_id: uuid.UUID | None = None
) -> list[PolledEvent]:
    """The verified activity's event (at most one), after keeping what it
    tells about where the bot is. No network: only a Redis write.
    `tenant_id` is the oc8 organisation (core passes it); without it no
    reference is kept."""
    activity = _activity(body)
    if activity is None:
        return []
    tenant = str(credential.get("tenant_id") or "").strip()
    if tenant and api.activity_tenant(activity).lower() != tenant.lower():
        logger.warning(
            "dropped a verified Teams activity for another Entra tenant than the bot's login"
        )
        return []
    keep, forget = api.references(activity)
    if (keep or forget) and tenant_id is not None:
        try:
            await references.update(login_key(credential, tenant_id), keep, forget)
        except Exception as exc:
            logger.warning("could not keep Teams conversation references (%s)", type(exc).__name__)
    payload = api.message_event(
        activity,
        str(credential.get("app_id") or ""),
        tenant,
        secret=str(credential.get("app_password") or ""),
    )
    if payload is None:
        return []
    base = str(payload["conversation_id"]).partition(";messageid=")[0]
    return [
        PolledEvent(
            delivery_id=f"{base}:{payload['activity_id']}",
            payload=payload,
            summary=api.render_summary(payload),
        )
    ]


async def channel_options(
    login_fields: dict[str, str], *, tenant_id: uuid.UUID | None = None
) -> list[dict[str, str]]:
    """The channels and group chats the bot has heard from, for the
    trigger's `channels` setting, in this organisation (`tenant_id`, which
    core passes; without it there are none). The login must first prove it
    holds a working secret, so a login that only copies another bot's app id
    sees nothing."""
    async with api.Client.from_fields(login_fields) as client:
        await client.token(api.BOT_SCOPE)
    if tenant_id is None:
        return []
    options: list[dict[str, str]] = api.reference_options(
        await references.load(login_key(login_fields, tenant_id))
    )
    return options


def register(contrib: Any) -> None:
    contrib.add_webhook_source(
        EVENT_TYPE,
        verify,
        parse,
        credential_type=CREDENTIAL_TYPE,
        merge=api.merge,
        match=api.match,
        check=api.check,
        routing_field=ROUTING_FIELD,
        route=route,
    )
    contrib.add_trigger_options("channels", channel_options)
