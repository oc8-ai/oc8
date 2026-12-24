"""Discord over its HTTP API (v10): everything this capa knows about Discord.

Used from two places. The bridge (`tools.py`) calls it with the bot token
core put in its environment; core's process loads this file by path
(`events/source.py`, `credential.py`) for the poller, the connection test
and the trigger's channel choices. It needs only `httpx` and the standard
library, and it talks to fixed hosts only: the API at discord.com and, for
attachments, Discord's own CDN hosts -- never an address a person or a
message supplied.

What the official documentation says, checked 2026-11 (docs.discord.com,
"developers/resources/message", ".../user", ".../guild", ".../channel",
"developers/events/gateway", "developers/topics/rate-limits"):

* `GET /channels/{id}/messages` takes `after` (a message id) and `limit`
  (1-100, default 50) and answers newest first. ASSUMPTION, not spelled out
  there: with `after` and more than `limit` newer messages, the ones right
  after the id are returned (the oldest of the newer ones), so paging
  forward loses nothing. `_new_messages` relies on it.
* Without the privileged Message Content intent, `content`, `embeds`,
  `attachments` and `components` of a message come back empty over HTTP
  too, except for messages the bot sent, direct messages with it and
  messages that mention it.
* There is no documented endpoint that lists a bot's direct-message
  channels: `POST /users/@me/channels` opens (or returns) the one with a
  given user. So direct messages can only be polled for users named in the
  trigger; finding out that somebody new wrote needs the Gateway.
* Nothing in the current documentation requires a bot to have connected to
  the Gateway before it may send messages over HTTP. ASSUMPTION: it need
  not; if Discord refuses, its error is passed on.
* Editing another author's content is not possible, and deleting another
  author's message needs Manage Messages; this capa refuses both itself.
* A 429 carries `retry_after` (seconds, a float) in its JSON body and a
  `Retry-After` header.
* A message is at most 2000 characters; a request with files at most 25 MiB.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

logger = logging.getLogger(__name__)

API = "https://discord.com/api/v10"
TOKEN_ENV = "DISCORD_BOT_TOKEN"
#: The hosts an attachment is downloaded from; any other URL is refused.
ATTACHMENT_HOSTS = frozenset({"cdn.discordapp.com", "media.discordapp.net"})
TIMEOUT = 20.0
#: Longest message Discord takes.
MESSAGE_MAX = 2000
#: A long answer is sent as at most this many messages.
MAX_PARTS = 10
#: Seconds one call waits on rate limits, all retries together.
MAX_RATE_LIMIT_WAIT = 10.0
#: Largest attachment fetched or uploaded: core keeps run files up to 25 MB,
#: and Discord takes requests up to 25 MiB.
MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_TEXT_CHARS = 4000
#: Bounds of a poll.
MAX_EVENTS_PER_POLL = 20
MAX_WATCHED = 25
PAGE = 50
#: Message types that are something a person wrote: DEFAULT and REPLY.
_WRITTEN = frozenset({0, 19})
#: Channel types: text, DM, announcement, and the three thread types.
_TEXT_CHANNELS = frozenset({0, 5})
_DM = 1
_THREADS = frozenset({10, 11, 12})
# An id is taken in exactly one spelling (always `fullmatch`, never trimmed
# or converted): core keys its one-per-target rule on the argument as the
# model wrote it, so two spellings of one target would be two targets to
# core and one to Discord. A snowflake is 17 to 20 digits, no leading zero.
_SNOWFLAKE = re.compile(r"[1-9][0-9]{16,19}")
#: One emoji: a Unicode one, or `name:id` for a server's own.
_EMOJI = re.compile(r"[^\s:<>/\\\x00-\x1f\x7f]{1,32}|[A-Za-z0-9_]{2,32}:[1-9][0-9]{16,19}")
_CONTROL = re.compile("[\\x00-\\x1f\\x7f\\u2028\\u2029]")

#: Swapped for an `httpx.MockTransport` by the tests; None is the network.
transport: httpx.AsyncBaseTransport | None = None
#: Swapped by the tests so a rate-limit wait takes no time.
sleep: Callable[[float], Awaitable[None]] = asyncio.sleep


class DiscordError(RuntimeError):
    """A failure worded for the agent and the operator: our own text, never
    the token. `reason` is "auth", "unreachable" or "invalid" when known."""

    def __init__(self, message: str, *, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason


def snowflake(value: Any, what: str) -> str:
    """`value` when it is exactly a Discord id; nothing is trimmed or
    converted, so one id has one spelling."""
    if not isinstance(value, str) or not _SNOWFLAKE.fullmatch(value):
        raise DiscordError(
            f"`{what}` must be a Discord id: 17 to 20 digits and nothing else (no spaces).",
            reason="invalid",
        )
    return value


def one_line(value: Any, limit: int = 200) -> str:
    """Text from Discord as one line, cut: nothing a name or a title says
    can add a line to what the model reads."""
    return " ".join(_CONTROL.sub(" ", str(value if value is not None else "")).split())[:limit]


def _size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    value, unit = (n / 1024, "KB") if n < 1024 * 1024 else (n / (1024 * 1024), "MB")
    return f"{value:.1f}".removesuffix(".0") + f" {unit}"


def split_message(text: str, limit: int = MESSAGE_MAX) -> list[str]:
    """`text` as messages of at most `limit` characters, cut at a paragraph,
    a line or a space where one is near, never in the middle of a word when
    it can be helped. Raises when it would take more than `MAX_PARTS`."""
    text = text.strip()
    if not text:
        raise DiscordError("`text` is required.", reason="invalid")
    parts: list[str] = []
    while len(text) > limit:
        window = text[:limit]
        cut = -1
        for separator in ("\n\n", "\n", " "):
            cut = window.rfind(separator)
            if cut >= limit // 2:
                break
            cut = -1
        if cut < 0:
            cut = limit
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        parts.append(text)
    if len(parts) > MAX_PARTS:
        raise DiscordError(
            f"The text is too long: it would take {len(parts)} messages and at most "
            f"{MAX_PARTS} are sent. Shorten it, or upload it as a file.",
            reason="invalid",
        )
    return parts


@dataclass(frozen=True)
class Bot:
    id: str
    name: str


class Client:
    """One bot token's calls. Every failure is a `DiscordError`."""

    def __init__(self, token: str) -> None:
        self._token = token.strip()
        if not self._token:
            raise DiscordError(
                "No bot token is set. Choose a Discord bot login for this agent.", reason="auth"
            )
        self._bot: Bot | None = None
        self._http: httpx.AsyncClient | None = None
        #: The transport the connection pool was opened on (the tests swap it).
        self.opened_on: Any = None

    def _client(self) -> httpx.AsyncClient:
        """One connection pool for all of this client's calls: a poll, or a
        bridge process, reuses its connections. Closed by `aclose` (or
        `async with`)."""
        if self._http is None or self.opened_on is not transport:
            self._http = httpx.AsyncClient(timeout=TIMEOUT, transport=transport)
            self.opened_on = transport
        return self._http

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    async def __aenter__(self) -> Client:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Client:
        return cls(env.get(TOKEN_ENV, ""))

    @classmethod
    def from_fields(cls, fields: Mapping[str, str]) -> Client:
        return cls(str(fields.get("token") or ""))

    def scrub(self, text: str) -> str:
        return text.replace(self._token, "***") if self._token else text

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Any = None,
        files: Any = None,
        data: Any = None,
    ) -> Any:
        """One API call; the decoded JSON answer, or None for an empty one.
        A 429 is waited out and tried again while the waits stay within
        `MAX_RATE_LIMIT_WAIT` seconds together; past that it is an error
        that says how long Discord asked to wait."""
        headers = {
            "Authorization": f"Bot {self._token}",
            "User-Agent": "DiscordBot (https://oc8.ai, 1.0)",
        }
        waited = 0.0
        while True:
            try:
                response = await self._client().request(
                    method,
                    f"{API}{path}",
                    params=params,
                    json=json_body,
                    files=files,
                    data=data,
                    headers=headers,
                )
            except httpx.TimeoutException:
                raise DiscordError(
                    "Discord did not answer in time. Try again.", reason="unreachable"
                ) from None
            except httpx.HTTPError as exc:
                raise DiscordError(
                    f"Discord is not reachable ({type(exc).__name__}).", reason="unreachable"
                ) from None
            if response.status_code != 429:
                return self._answer(response)
            wait = _retry_after(response)
            if waited + wait > MAX_RATE_LIMIT_WAIT:
                raise DiscordError(
                    f"Discord is rate limiting this bot; it asked to wait {wait:.0f} seconds. "
                    "Try again later.",
                    reason="unreachable",
                )
            waited += wait
            await sleep(wait)

    def _answer(self, response: httpx.Response) -> Any:
        if response.status_code == 204 or not response.content:
            if response.is_success:
                return None
        try:
            body = response.json()
        except ValueError:
            body = None
        if response.is_success:
            return body
        code = body.get("code") if isinstance(body, dict) else None
        said = one_line(body.get("message") if isinstance(body, dict) else "", 200)
        status = response.status_code
        if status == 401:
            raise DiscordError(
                "Discord refused the bot token. Copy the token again from the Developer "
                "Portal (Bot -> Reset Token) into the login.",
                reason="auth",
            )
        if status == 403 and code == 50001:
            raise DiscordError(
                "The bot has no access to that channel or server. Invite it to the server "
                "and give its role View Channels there.",
                reason="invalid",
            )
        if status == 403 and code == 50007:
            raise DiscordError(
                "That user does not accept direct messages from this bot (they share no "
                "server, or the user turned them off).",
                reason="invalid",
            )
        if status == 403:
            raise DiscordError(
                "The bot lacks a permission for this in that channel. It needs View "
                "Channels, Send Messages, Send Messages in Threads, Read Message History, "
                "Add Reactions and Attach Files. "
                f"(Discord: {self.scrub(said) or status})",
                reason="invalid",
            )
        if status == 404:
            raise DiscordError(
                f"Discord does not know that ({self.scrub(said) or 'not found'}). Check the ids.",
                reason="invalid",
            )
        if status == 413 or code == 40005:
            raise DiscordError("The file is too large for Discord.", reason="invalid")
        if status >= 500:
            raise DiscordError(f"Discord has a problem (HTTP {status}). Try again later.")
        raise DiscordError(
            f"Discord rejected the request (HTTP {status}): {self.scrub(said) or 'no reason'}",
            reason="invalid",
        )

    # --- who and where ----------------------------------------------------

    async def me(self) -> Bot:
        if self._bot is None:
            user = await self.request("GET", "/users/@me")
            self._bot = Bot(id=str(user["id"]), name=_display_name(user))
        return self._bot

    async def user(self, user_id: str) -> dict[str, Any]:
        user = await self.request("GET", f"/users/{snowflake(user_id, 'user_id')}")
        return _user(user)

    async def channels(self, limit: int = 200) -> tuple[list[dict[str, Any]], bool]:
        """The text channels the bot can see, over all its servers, and
        whether the list was cut at `limit`."""
        guilds = await self.request("GET", "/users/@me/guilds", params={"limit": 200})
        out: list[dict[str, Any]] = []
        truncated = len(guilds or []) > 20
        for guild in (guilds or [])[:20]:
            listed = await self.request("GET", f"/guilds/{guild['id']}/channels")
            for channel in sorted(listed or [], key=lambda c: int(c.get("position") or 0)):
                if channel.get("type") not in _TEXT_CHANNELS:
                    continue
                if len(out) >= limit:
                    return out, True
                out.append(
                    {
                        "id": str(channel["id"]),
                        "name": one_line(channel.get("name"), 100),
                        "server": one_line(guild.get("name"), 100),
                        "server_id": str(guild["id"]),
                        "kind": "announcement" if channel.get("type") == 5 else "text",
                    }
                )
        return out, truncated

    async def channel(self, channel_id: str) -> dict[str, Any]:
        return dict(await self.request("GET", f"/channels/{snowflake(channel_id, 'channel_id')}"))

    async def dm_channel(self, user_id: str) -> str:
        opened = await self.request(
            "POST", "/users/@me/channels", json_body={"recipient_id": snowflake(user_id, "user_id")}
        )
        return str(opened["id"])

    # --- reading ----------------------------------------------------------

    async def messages(
        self,
        channel_id: str,
        *,
        limit: int = 20,
        before: str = "",
        after: str = "",
    ) -> list[dict[str, Any]]:
        """Raw messages, newest first, as Discord answers."""
        params: dict[str, Any] = {"limit": max(1, min(int(limit), 100))}
        if before:
            params["before"] = snowflake(before, "before")
        # "0" is the position of a channel that was empty: everything in it
        # is newer, so no `after` is sent.
        if after and after != "0":
            params["after"] = snowflake(after, "after")
        found = await self.request(
            "GET", f"/channels/{snowflake(channel_id, 'channel_id')}/messages", params=params
        )
        return list(found or [])

    async def message(self, channel_id: str, message_id: str) -> dict[str, Any]:
        return dict(
            await self.request(
                "GET",
                f"/channels/{snowflake(channel_id, 'channel_id')}"
                f"/messages/{snowflake(message_id, 'message_id')}",
            )
        )

    async def attachment(
        self, channel_id: str, message_id: str, attachment_id: str
    ) -> tuple[dict[str, Any], bytes]:
        """One attachment of a message: its details and its bytes, from
        Discord's own CDN only and at most `MAX_FILE_BYTES`."""
        wanted = snowflake(attachment_id, "attachment_id")
        raw = await self.message(channel_id, message_id)
        found = next((a for a in raw.get("attachments") or [] if str(a.get("id")) == wanted), None)
        if found is None:
            raise DiscordError(
                "That message has no attachment with this id. Without the Message Content "
                "intent Discord lists attachments only on direct messages and mentions.",
                reason="invalid",
            )
        size = int(found.get("size") or 0)
        if size > MAX_FILE_BYTES:
            raise DiscordError(
                f"The attachment is {_size(size)}; at most {_size(MAX_FILE_BYTES)} is fetched.",
                reason="invalid",
            )
        url = httpx.URL(str(found.get("url") or ""))
        if url.scheme != "https" or url.host not in ATTACHMENT_HOSTS:
            raise DiscordError("The attachment is not on Discord's file servers.", reason="invalid")
        data = bytearray()
        try:
            async with self._client().stream("GET", url) as response:
                if response.status_code != 200:
                    raise DiscordError(
                        f"The attachment could not be fetched (HTTP {response.status_code})."
                    )
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > MAX_FILE_BYTES:
                        raise DiscordError(
                            f"The attachment is larger than {_size(MAX_FILE_BYTES)}.",
                            reason="invalid",
                        )
        except httpx.HTTPError as exc:
            raise DiscordError(
                f"The attachment could not be fetched ({type(exc).__name__}).",
                reason="unreachable",
            ) from None
        return _attachment(found), bytes(data)

    # --- writing ----------------------------------------------------------

    async def send(
        self,
        channel_id: str,
        text: str,
        *,
        reply_to: str | None = None,
        file: tuple[str, bytes, str] | None = None,
        ping_named: bool = True,
    ) -> dict[str, Any]:
        """Post `text` to a channel, split into several messages when it is
        longer than one may be; the first one answers `reply_to` -- which
        must be a message of this channel (`_replied_to`) -- and carries
        `file`. Mentions: only users are ever pinged (never @everyone, @here
        or a role), without `ping_named` not those the text names either; a
        reply pings its author."""
        channel = snowflake(channel_id, "channel_id")
        parts = split_message(text) if text.strip() or file is None else [""]
        if reply_to is not None:
            # Decided by `is not None`, never by truthiness: a reply target
            # that is given is always checked, whatever it is.
            # A reply goes to a real message in THIS channel or not at all:
            # it must never turn into a free-standing post somewhere the
            # caller named, which is what a reply-only guardrail rules out.
            await self._replied_to(channel, snowflake(reply_to, "message_id"))
        ids: list[str] = []
        for index, part in enumerate(parts):
            body: dict[str, Any] = {
                "content": part,
                "allowed_mentions": {
                    "parse": ["users"] if ping_named else [],
                    "replied_user": True,
                },
            }
            if index == 0 and reply_to is not None:
                # `fail_if_not_exists` true (Discord's default): were the
                # message deleted meanwhile, Discord refuses instead of
                # posting a plain message.
                body["message_reference"] = {
                    "message_id": snowflake(reply_to, "message_id"),
                    "channel_id": channel,
                    "fail_if_not_exists": True,
                }
            if index == 0 and file is not None:
                name, data, mime = file
                body["attachments"] = [{"id": 0, "filename": name}]
                sent = await self.request(
                    "POST",
                    f"/channels/{channel}/messages",
                    data={"payload_json": json.dumps(body)},
                    files={"files[0]": (name, data, mime)},
                )
            else:
                sent = await self.request("POST", f"/channels/{channel}/messages", json_body=body)
            ids.append(str(sent["id"]))
        return {"channel_id": channel, "message_ids": ids, "messages": len(ids)}

    async def _replied_to(self, channel: str, message_id: str) -> None:
        try:
            raw = await self.message(channel, message_id)
        except DiscordError as exc:
            if exc.reason != "invalid":
                raise
            raise DiscordError(
                "There is no such message in that channel, so nothing was posted: a reply "
                "needs the channel id and message id of a real message (as the new-message "
                "event or a read tool gave them).",
                reason="invalid",
            ) from None
        if str(raw.get("channel_id") or channel) != channel:
            raise DiscordError(
                "That message is in another channel, so nothing was posted.", reason="invalid"
            )

    async def _own(self, channel_id: str, message_id: str, verb: str) -> None:
        raw = await self.message(channel_id, message_id)
        bot = await self.me()
        if str((raw.get("author") or {}).get("id")) != bot.id:
            raise DiscordError(
                f"Only the bot's own messages can be {verb}; this one was written by "
                "somebody else.",
                reason="invalid",
            )

    async def edit(self, channel_id: str, message_id: str, text: str) -> dict[str, Any]:
        text = text.strip()
        if not text or len(text) > MESSAGE_MAX:
            raise DiscordError(
                f"`text` must be 1 to {MESSAGE_MAX} characters to edit a message.",
                reason="invalid",
            )
        await self._own(channel_id, message_id, "edited")
        await self.request(
            "PATCH",
            f"/channels/{snowflake(channel_id, 'channel_id')}"
            f"/messages/{snowflake(message_id, 'message_id')}",
            json_body={"content": text, "allowed_mentions": {"parse": ["users"]}},
        )
        return {"channel_id": str(channel_id), "message_id": str(message_id), "edited": True}

    async def delete(self, channel_id: str, message_id: str) -> dict[str, Any]:
        await self._own(channel_id, message_id, "deleted")
        await self.request(
            "DELETE",
            f"/channels/{snowflake(channel_id, 'channel_id')}"
            f"/messages/{snowflake(message_id, 'message_id')}",
        )
        return {"channel_id": str(channel_id), "message_id": str(message_id), "deleted": True}

    async def react(self, channel_id: str, message_id: str, emoji: str) -> dict[str, Any]:
        if not isinstance(emoji, str) or not _EMOJI.fullmatch(emoji):
            raise DiscordError(
                "`emoji` must be one emoji (e.g. 👍), or name:id for a server's own.",
                reason="invalid",
            )
        await self.request(
            "PUT",
            f"/channels/{snowflake(channel_id, 'channel_id')}"
            f"/messages/{snowflake(message_id, 'message_id')}"
            f"/reactions/{quote(emoji, safe='')}/@me",
        )
        return {"channel_id": str(channel_id), "message_id": str(message_id), "reacted": emoji}


def _retry_after(response: httpx.Response) -> float:
    try:
        body = response.json()
        value = float(body.get("retry_after") or 0) if isinstance(body, dict) else 0.0
    except (ValueError, TypeError):
        value = 0.0
    if value <= 0:
        try:
            value = float(response.headers.get("Retry-After", "1"))
        except ValueError:
            value = 1.0
    return max(value, 0.05)


def _display_name(user: Mapping[str, Any]) -> str:
    return one_line(user.get("global_name") or user.get("username") or "unknown", 100)


def _user(user: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": str(user.get("id") or ""),
        "display_name": _display_name(user),
        "username": one_line(user.get("username"), 100),
        "bot": bool(user.get("bot")),
    }


def _attachment(raw: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": str(raw.get("id") or ""),
        "name": one_line(raw.get("filename") or "file", 200),
        "type": one_line(raw.get("content_type") or "application/octet-stream", 100),
        "size": int(raw.get("size") or 0),
    }


def shape_message(raw: Mapping[str, Any]) -> dict[str, Any]:
    """A message as the tools hand it on: compact, and its text cut."""
    author = raw.get("author") or {}
    text = str(raw.get("content") or "")
    out: dict[str, Any] = {
        "id": str(raw.get("id") or ""),
        "channel_id": str(raw.get("channel_id") or ""),
        "author": {
            "id": str(author.get("id") or ""),
            "name": _display_name(author),
            "bot": bool(author.get("bot")) or bool(raw.get("webhook_id")),
        },
        "time": str(raw.get("timestamp") or ""),
        "text": text[:MAX_TEXT_CHARS],
    }
    if len(text) > MAX_TEXT_CHARS:
        out["text_truncated"] = True
    if raw.get("edited_timestamp"):
        out["edited"] = True
    reference = raw.get("message_reference") or {}
    if reference.get("message_id"):
        out["reply_to"] = str(reference["message_id"])
    if isinstance(raw.get("thread"), dict):
        out["thread_id"] = str(raw["thread"].get("id") or "")
    attachments = [_attachment(a) for a in raw.get("attachments") or []][:20]
    if attachments:
        out["attachments"] = attachments
    return out


def file_argument(value: Any) -> tuple[str, bytes, str]:
    """The file core put in place of a run-file id (`x-oc8-file`): its name,
    bytes and type."""
    if not isinstance(value, dict) or not value.get("content_base64"):
        raise DiscordError(
            "`file` must be the id of a file of this run (from a tool that returned one, "
            "or write_output_file).",
            reason="invalid",
        )
    try:
        data = base64.b64decode(str(value["content_base64"]), validate=True)
    except (binascii.Error, ValueError):
        raise DiscordError("The file could not be read.", reason="invalid") from None
    if len(data) > MAX_FILE_BYTES:
        raise DiscordError(
            f"The file is {_size(len(data))}; at most {_size(MAX_FILE_BYTES)} is uploaded.",
            reason="invalid",
        )
    name = one_line(value.get("name") or "file", 200).replace("/", "_") or "file"
    return name, data, one_line(value.get("mime_type") or "application/octet-stream", 100)


# --- the "new message" trigger ----------------------------------------------------


def _listed(value: Any) -> list[str]:
    return [str(i) for i in value] if isinstance(value, list) else str(value or "").split(",")


def _ids(value: Any) -> list[str]:
    """A list setting's ids: only exact ids count (`_misspelt` names the
    rest), so a setting and a tool name a channel the same way."""
    return list(dict.fromkeys(i for i in _listed(value) if _SNOWFLAKE.fullmatch(i)))


def _misspelt(config: Mapping[str, Any]) -> list[str]:
    """Why entries of the trigger's lists are ignored: they are no ids."""
    return [
        f"the setting {key} holds {item[:40]!r}, which is no Discord id: it is ignored"
        for key in ("channels", "dm_users", "ignore_from")
        for item in _listed(config.get(key))
        if item and not _SNOWFLAKE.fullmatch(item)
    ]


def merge(configs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Several triggers' settings as the one config a poll covers them all
    with: every channel and every direct-message user any of them names, and
    the triggers' own settings as `rules`, so the poll can leave out what
    none of them wants."""
    channels: list[str] = []
    users: list[str] = []
    for config in configs:
        channels += [c for c in _ids(config.get("channels")) if c not in channels]
        users += [u for u in _ids(config.get("dm_users")) if u not in users]
    return {"channels": channels, "dm_users": users, "rules": [dict(c) for c in configs]}


def match(config: Mapping[str, Any], payload: Mapping[str, Any]) -> bool:
    """Whether a trigger with these settings wants this message: a direct
    message from a user it names, or a message in a channel it watches (or a
    thread of one) -- there only one that mentions the bot unless
    `only_mentions` is off -- that passes its text filter and is not from a
    user it ignores."""
    author = str(payload.get("author_id") or "")
    if author in _ids(config.get("ignore_from")):
        return False
    wanted = str(config.get("contains") or "").strip().lower()
    if wanted and wanted not in str(payload.get("text") or "").lower():
        return False
    if payload.get("is_dm"):
        return author in _ids(config.get("dm_users"))
    watched = _ids(config.get("channels"))
    if payload.get("channel_id") not in watched and payload.get("parent_id") not in watched:
        return False
    only_mentions = config.get("only_mentions", True)
    if isinstance(only_mentions, str):
        only_mentions = only_mentions.strip().lower() != "false"
    return bool(payload.get("mentions_bot")) or not only_mentions


def check(config: Mapping[str, Any]) -> str | None:
    """Why a trigger's settings are refused as a whole: one that watches
    nothing would never start the agent, and say nothing about it."""
    if not _ids(config.get("channels")) and not _ids(config.get("dm_users")):
        return (
            "Choose at least one channel to watch, or name a user whose direct messages "
            "start the agent: with neither, this trigger would never fire."
        )
    return None


def render_summary(payload: Mapping[str, Any]) -> str:
    """The plain text the agent's run receives for a new message: where it
    came from, the ids the tools take, who wrote it, its attachments, and
    last its text, every line quoted with "> ". Every value above the text
    is one line and cut, so nothing a message says can pass for one of them."""
    where = (
        "Direct message"
        if payload.get("is_dm")
        else f"#{one_line(payload.get('channel_name') or 'channel', 100)}"
        + (f" on {one_line(payload['server_name'], 100)}" if payload.get("server_name") else "")
    )
    lines = [
        f"Platform: Discord, through the bot {one_line(payload.get('bot_name'), 100)}",
        f"Where: {where}",
        f"Channel id: {one_line(payload.get('channel_id'), 30)}",
        f"Message id: {one_line(payload.get('message_id'), 30)}",
        "To answer, call discord_reply with this channel id and message id; the answer "
        "appears in the same place, as a reply to this message.",
        f"From: {one_line(payload.get('author_name'), 100)} "
        f"(user id {one_line(payload.get('author_id'), 30)})",
    ]
    if payload.get("mentions_bot"):
        lines.append("The message mentions the bot.")
    listed = payload.get("attachments") or []
    if listed:
        lines += ["", "Attachments (fetch one with discord_get_attachment):"]
        for item in listed[:10]:
            lines.append(
                f"- attachment id {one_line(item.get('id'), 30)}: "
                f"{one_line(item.get('name'), 200)} "
                f"({one_line(item.get('type'), 100)}, {_size(int(item.get('size') or 0))})"
            )
    text = str(payload.get("text") or "")
    if payload.get("text_truncated"):
        lines += ["", f"(Text truncated: showing the first {MAX_TEXT_CHARS:,} characters.)"]
    if text:
        lines += ["", "Text:", *[f"> {line}" if line else ">" for line in text.splitlines()]]
    else:
        lines += [
            "",
            "Text: (none. If the message had text, the bot lacks the Message Content "
            "intent: without it Discord shows text only in direct messages and mentions.)",
        ]
    return "\n".join(lines)


def _newer(a: str, b: str) -> bool:
    return int(a) > int(b)


async def poll(
    client: Client, config: Mapping[str, Any], cursor: Mapping[str, Any] | None
) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    """`(next_cursor, events, skipped)` for the messages that arrived in what
    `config` watches: its `channels`, the active threads under them, and the
    direct-message channels of its `dm_users`. Each event is `{delivery_id,
    payload, summary}`.

    The cursor keeps the last message id seen per channel
    (`{"channels": {id: last_id}}`) and what was learnt about a channel
    (`info`), a user's direct-message channel (`dms`). Whatever becomes
    watched later -- a channel added to a trigger, a user newly named, a
    trigger that joins the poll -- has no position and only records where
    it stands now: nothing that is already there fires. The one exception
    is a thread opened under a channel since that channel was last read:
    it is read from its beginning. A server or channel the bot lost access
    to is named in `skipped`, left out of the cursor, and the rest is still
    polled. Never an event for the
    bot's own messages, another bot's or a webhook's, a system message, or
    an edit (an edited message keeps its id, which is behind the position).

    `config["rules"]` (from `merge`) are the settings of the triggers this
    poll serves; a message none of them wants is passed over without using
    up the poll's budget. Bounds: at most `MAX_WATCHED` channels a poll (the
    rest are named in `skipped` and logged) and `MAX_EVENTS_PER_POLL`
    events; a channel that still has more is continued by the next poll."""
    previous = cursor if isinstance(cursor, Mapping) else {}
    positions: dict[str, str] = {
        str(k): str(v) for k, v in dict(previous.get("channels") or {}).items()
    }
    info: dict[str, dict[str, str]] = {
        str(k): dict(v) for k, v in dict(previous.get("info") or {}).items()
    }
    dms: dict[str, str] = {str(k): str(v) for k, v in dict(previous.get("dms") or {}).items()}
    rules = [r for r in config.get("rules") or [config] if isinstance(r, Mapping)]
    skipped: list[str] = list(dict.fromkeys(n for rule in rules for n in _misspelt(rule)))
    #: Where each channel stood when this poll began.
    previous_positions = dict(positions)
    bot = await client.me()

    async def learn(channel_id: str) -> dict[str, str]:
        if channel_id not in info:
            raw = await client.channel(channel_id)
            info[channel_id] = {
                "name": one_line(raw.get("name"), 100),
                "guild": str(raw.get("guild_id") or ""),
                "parent": str(raw.get("parent_id") or "") if raw.get("type") in _THREADS else "",
                "dm": "1" if raw.get("type") == _DM else "",
            }
        return info[channel_id]

    watched: list[str] = []
    for channel_id in _ids(config.get("channels")):
        try:
            await learn(channel_id)
        except DiscordError as exc:
            if exc.reason in ("auth", "unreachable", None):
                raise
            skipped.append(f"channel {channel_id} cannot be read: {exc}")
            continue
        watched.append(channel_id)
    # Threads are channels of their own: a watched channel's active threads
    # are watched with it. One call per server.
    threads: list[str] = []
    lost: set[str] = set()
    for guild in dict.fromkeys(info[c]["guild"] for c in watched if info[c]["guild"]):
        try:
            active = await client.request("GET", f"/guilds/{guild}/threads/active")
        except DiscordError as exc:
            # One server gone (the bot was removed from it) must not stop
            # the poll for every other server, channel and direct message.
            if exc.reason != "invalid":
                raise
            skipped.append(f"no access to server {guild}: its threads are not read ({exc})")
            continue
        for thread in (active or {}).get("threads") or []:
            parent = str(thread.get("parent_id") or "")
            if parent in watched:
                thread_id = str(thread["id"])
                # A thread opened since its channel was last read is read
                # from its beginning: its first message may be the one that
                # asks the bot. (A thread's id is the moment it was opened.)
                # One that is older than that -- its channel is newly
                # watched, or it was archived and came back -- starts from
                # now, like anything else that becomes watched later.
                seen_parent = previous_positions.get(parent)
                if (
                    thread_id not in positions
                    and seen_parent is not None
                    and _newer(thread_id, seen_parent)
                ):
                    positions[thread_id] = thread_id
                info[thread_id] = {
                    "name": one_line(thread.get("name"), 100),
                    "guild": guild,
                    "parent": parent,
                    "dm": "",
                }
                threads.append(thread_id)
    direct: list[str] = []
    for user_id in _ids(config.get("dm_users")):
        try:
            if user_id not in dms:
                dms[user_id] = await client.dm_channel(user_id)
        except DiscordError as exc:
            if exc.reason in ("auth", "unreachable", None):
                raise
            skipped.append(f"direct messages with user {user_id} cannot be read: {exc}")
            continue
        info.setdefault(dms[user_id], {"name": "", "guild": "", "parent": "", "dm": "1"})
        direct.append(dms[user_id])

    targets = list(dict.fromkeys([*direct, *watched, *threads]))
    if len(targets) > MAX_WATCHED:
        note = (
            f"{len(targets)} channels and threads to watch; only {MAX_WATCHED} are read "
            "per poll, the rest are left out"
        )
        logger.warning("discord poll truncated: %s", note)
        skipped.append(note)
        targets = targets[:MAX_WATCHED]

    events: list[dict[str, Any]] = []
    full = False
    for channel_id in targets:
        last = positions.get(channel_id)
        if last is None:
            newest = await _guarded(client, channel_id, skipped, limit=1)
            if newest is None:
                lost.add(channel_id)
            else:
                positions[channel_id] = str(newest[0]["id"]) if newest else "0"
            continue
        if full:
            continue  # its position stays; the next poll reads it
        found = await _guarded(client, channel_id, skipped, limit=PAGE, after=last)
        if found is None:
            lost.add(channel_id)
            continue
        for raw in sorted(found, key=lambda m: int(m["id"])):
            message_id = str(raw["id"])
            if not _newer(message_id, last):
                continue
            author = raw.get("author") or {}
            payload = _payload(raw, bot, channel_id, info[channel_id], info)
            reason = ""
            if str(author.get("id")) == bot.id:
                reason = ""  # its own: not worth a note
            elif author.get("bot") or raw.get("webhook_id"):
                reason = f"a message from the bot {_display_name(author)} (bots are not answered)"
            elif raw.get("type") not in _WRITTEN:
                reason = ""
            elif any(match(rule, payload) for rule in rules):
                if len(events) >= MAX_EVENTS_PER_POLL:
                    full = True
                    note = (
                        f"more than {MAX_EVENTS_PER_POLL} new messages; the rest follow "
                        "with the next poll"
                    )
                    logger.info("discord poll truncated: %s", note)
                    skipped.append(note)
                    break
                events.append(
                    {
                        # Unique for the bot: a message id is unique on Discord.
                        "delivery_id": f"{channel_id}:{message_id}",
                        "payload": payload,
                        "summary": render_summary(payload),
                    }
                )
            if reason:
                skipped.append(reason)
            last = message_id
        positions[channel_id] = last

    # Forget what is no longer watched, so the cursor stays small and a
    # channel watched again later starts from then.
    # ... and what can no longer be read (no access, gone): when it comes
    # back it starts from then, not from where it was lost.
    kept = set(targets) - lost
    next_cursor = {
        "v": 1,
        "channels": {k: v for k, v in positions.items() if k in kept},
        "info": {k: v for k, v in info.items() if (k in kept or k in watched) and k not in lost},
        "dms": {k: v for k, v in dms.items() if v in kept},
    }
    return next_cursor, ([] if cursor is None else events), skipped


async def _guarded(
    client: Client, channel_id: str, skipped: list[str], **params: Any
) -> list[dict[str, Any]] | None:
    """A channel's messages, or None with a note when this one channel
    cannot be read (no access, gone): the others are still polled."""
    try:
        return await client.messages(channel_id, **params)
    except DiscordError as exc:
        if exc.reason != "invalid":
            raise
        skipped.append(f"channel {channel_id} cannot be read: {exc}")
        return None


def _payload(
    raw: Mapping[str, Any],
    bot: Bot,
    channel_id: str,
    channel: Mapping[str, str],
    info: Mapping[str, Mapping[str, str]],
) -> dict[str, Any]:
    author = raw.get("author") or {}
    text = str(raw.get("content") or "")
    parent = channel.get("parent") or ""
    name = channel.get("name") or ""
    if parent and info.get(parent, {}).get("name"):
        name = f"{info[parent]['name']} / {name}"
    return {
        "platform": "discord",
        "bot_id": bot.id,
        "bot_name": bot.name,
        "channel_id": channel_id,
        "channel_name": name,
        "server_id": channel.get("guild") or "",
        "parent_id": parent,
        # A thread is a channel on Discord: its id, when the message is in one.
        "thread_id": channel_id if parent else "",
        "is_dm": bool(channel.get("dm")),
        "message_id": str(raw.get("id") or ""),
        "author_id": str(author.get("id") or ""),
        "author_name": _display_name(author),
        "mentions_bot": any(str(u.get("id")) == bot.id for u in raw.get("mentions") or []),
        "text": text[:MAX_TEXT_CHARS],
        "text_truncated": len(text) > MAX_TEXT_CHARS,
        "time": str(raw.get("timestamp") or ""),
        "attachments": [_attachment(a) for a in raw.get("attachments") or []][:10],
    }


async def channel_options(client: Client) -> list[dict[str, str]]:
    """The channels the bot can see, for the trigger's `channels` setting."""
    listed, _truncated = await client.channels(limit=200)
    return [{"value": c["id"], "label": f"#{c['name']} ({c['server']})"} for c in listed]


async def check_login(client: Client) -> Bot:
    """The connection test: the token is a bot's and Discord accepts it."""
    return await client.me()
