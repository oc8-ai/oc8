"""Slack over its Web API: everything this capa knows about Slack.

Used from two places. The bridge (`tools.py`) calls it with the bot token
core put in its environment; core's process loads this file by path
(`events/source.py`, `credential.py`) for the poller, the connection test
and the trigger's channel choices. It needs only `httpx` and the standard
library, and it talks to Slack's own hosts only: the API at slack.com and,
for files, hosts under slack.com that Slack itself named -- never an
address a person or a message supplied, and never with the token to a file
Slack marks as hosted elsewhere.

What the official documentation says, checked 2026-11 (docs.slack.dev:
reference/methods/auth.test, conversations.history, conversations.replies,
users.conversations, conversations.open, chat.postMessage, reactions.add,
files.info, files.getUploadURLExternal, files.completeUploadExternal;
apis/web-api/rate-limits; the changelog of 2025-05-29; reference/objects/
file-object; messaging/formatting-message-text):

* `conversations.history` answers newest first, takes `oldest` (exclusive
  unless `inclusive`) and pages with `response_metadata.next_cursor`; a bot
  reads only conversations it is a member of. Replies in a thread are not
  part of it: they come from `conversations.replies`, oldest first.
* Both are Tier 3 (about 50 calls a minute) for an app built for one's own
  workspace, and 1 call a minute with at most 15 messages for a
  commercially distributed app that is not in the Slack Marketplace (since
  2025-05-29). A poll is sized for the first and asks for 15 a page so the
  second at least answers; such an app is too slow for a bot.
* `users.conversations` lists what the bot is a member of, direct-message
  channels included, so direct messages can be polled.
* A mention is `<@USERID>` in the text. `app_mention` exists only as a
  pushed event, which polling does not use.
* An edited message keeps its `ts` and gains `edited`; history has no
  separate record of the change.
* `chat.postMessage` takes `thread_ts` (the thread's parent, never a
  reply's) and about 4,000 characters are recommended per message, cut at
  40,000. `&`, `<` and `>` are control characters and are escaped here, so
  nothing in a text is parsed as a mention of everyone.
* Files: `files.getUploadURLExternal`, the bytes to its `upload_url`, then
  `files.completeUploadExternal`; a file is fetched from `url_private` with
  the token as a Bearer header, only from a Slack file host.
* A 429 carries `Retry-After` in seconds.

ASSUMPTIONS, not spelled out there: `conversations.replies` with `oldest`
may still answer the thread's parent first (handled by comparing `ts`);
posting with a `thread_ts` that names no message is not refused by Slack,
so `Client.send` looks the parent up itself before posting.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)

API = "https://slack.com/api"
TOKEN_ENV = "SLACK_BOT_TOKEN"
TIMEOUT = 20.0
#: Characters per message: Slack recommends about 4,000.
MESSAGE_MAX = 3900
#: A long answer is sent as at most this many messages.
MAX_PARTS = 10
#: Seconds one call waits on rate limits, all retries together.
MAX_RATE_LIMIT_WAIT = 10.0
#: Largest file fetched or uploaded: core keeps run files up to 25 MB.
MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_TEXT_CHARS = 4000
#: Bounds of a poll: events handed over, conversations whose history is
#: read, threads followed, and pages of one history read. Together at most
#: about 25 history/replies calls a poll, under Tier 3 at one poll a minute.
MAX_EVENTS_PER_POLL = 20
MAX_WATCHED = 15
MAX_THREADS = 8
MAX_PAGES = 3
#: Messages asked for per call: what every kind of app is allowed.
PAGE = 15
#: A thread is followed this long after its last message.
THREAD_SECONDS = 24 * 3600

# Ids are taken in exactly one spelling each (always `fullmatch`, never
# trimmed): core keys its one-per-target rule on the argument as the model
# wrote it, so two spellings of one target would be two targets to core and
# one to Slack.
_CHANNEL = re.compile(r"[CDG][A-Z0-9]{2,20}")
_USER = re.compile(r"[UW][A-Z0-9]{2,20}")
_FILE = re.compile(r"F[A-Z0-9]{2,20}")
#: A message's `ts` as Slack writes it: ten digits, a dot, six digits.
_TS = re.compile(r"[1-9][0-9]{9}\.[0-9]{6}")
_EMOJI = re.compile(r"[a-z0-9_+'\-]{1,80}(::skin-tone-[2-6])?")
_CONTROL = re.compile("[\\x00-\\x1f\\x7f\\u2028\\u2029]")
#: The errors that mean one conversation (or thread) is gone for this bot for
#: good: only these make the poller forget its position. Everything else --
#: `internal_error`, `fatal_error`, `service_unavailable`, `request_timeout`,
#: `ratelimited`, a code nobody has seen yet -- is an outage: the poll fails,
#: every position stays, and core tries again after its back-off. Token
#: errors (`invalid_auth`, `missing_scope`, ...) fail the poll the same way.
_GONE = frozenset(
    {
        "channel_not_found",
        "not_in_channel",
        "is_archived",
        "thread_not_found",
        "method_not_supported_for_channel_type",
    }
)
_AUTH_ERRORS = frozenset(
    {"invalid_auth", "not_authed", "account_inactive", "token_revoked", "token_expired"}
)

#: Swapped for an `httpx.MockTransport` by the tests; None is the network.
transport: httpx.AsyncBaseTransport | None = None
#: Swapped by the tests so a rate-limit wait takes no time.
sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
#: Swapped by the tests: "now", which is where a newly watched conversation
#: starts. The local clock; a few seconds apart from Slack's at most.
clock: Callable[[], float] = time.time


class SlackError(RuntimeError):
    """A failure worded for the agent and the operator: our own text, never
    the token. `reason` is "auth", "unreachable" or "invalid" when known."""

    def __init__(self, message: str, *, reason: str | None = None, code: str = "") -> None:
        super().__init__(message)
        self.reason = reason
        #: Slack's own error code (`channel_not_found`), when Slack gave one.
        self.code = code


def _id(pattern: re.Pattern[str], value: Any, what: str, example: str) -> str:
    """`value` when it is exactly an id of that kind; nothing is trimmed or
    converted, so one id has one spelling."""
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise SlackError(
            f"`{what}` must be a Slack id exactly like {example} (no spaces or other "
            "characters around it).",
            reason="invalid",
        )
    return value


def channel_id(value: Any, what: str = "channel_id") -> str:
    return _id(_CHANNEL, value, what, "C0123ABCD")


def user_id(value: Any, what: str = "user_id") -> str:
    return _id(_USER, value, what, "U0123ABCD")


@dataclass(frozen=True)
class MessageId:
    """A message's id as the tools hand it out and take it: the channel, the
    thread's parent when the message is a reply in a thread, and the
    message's own `ts` -- `C…:ts` or `C…:thread_ts:ts`. A `ts` alone is only
    unique within its channel."""

    channel: str
    thread: str
    ts: str

    @classmethod
    def parse(cls, value: Any, what: str = "message_id") -> MessageId:
        """The one spelling of a message's id: `C…:ts`, or `C…:thread_ts:ts`
        for a reply in a thread (never with the parent's own `ts` twice).
        Anything else -- spaces, a line break, a shortened `ts` -- is
        refused, never repaired: core keys its rules on the string itself."""
        parts = value.split(":") if isinstance(value, str) else []
        if (
            len(parts) in (2, 3)
            and _CHANNEL.fullmatch(parts[0])
            and all(_TS.fullmatch(part) for part in parts[1:])
            and (len(parts) == 2 or parts[1] != parts[2])
        ):
            return cls(parts[0], parts[1] if len(parts) == 3 else "", parts[-1])
        raise SlackError(
            f"`{what}` must be a message id exactly as the new-message event or a read "
            "tool gave it, like C0123ABCD:1700000000.000100.",
            reason="invalid",
        )

    @classmethod
    def of(cls, channel: str, raw: Mapping[str, Any]) -> MessageId:
        ts = str(raw.get("ts") or "")
        thread = str(raw.get("thread_ts") or "")
        return cls(channel, thread if thread and thread != ts else "", ts)

    @property
    def root(self) -> str:
        """The `ts` of the thread this message is in, or would start."""
        return self.thread or self.ts

    def __str__(self) -> str:
        return ":".join(part for part in (self.channel, self.thread, self.ts) if part)


def one_line(value: Any, limit: int = 200) -> str:
    """Text from Slack as one line, cut: nothing a name or a title says can
    add a line to what the model reads."""
    return " ".join(_CONTROL.sub(" ", str(value if value is not None else "")).split())[:limit]


def _size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    value, unit = (n / 1024, "KB") if n < 1024 * 1024 else (n / (1024 * 1024), "MB")
    return f"{value:.1f}".removesuffix(".0") + f" {unit}"


def escape(text: str) -> str:
    """`text` with Slack's three control characters as entities: nothing in
    it is parsed as a mention (`<!channel>`, `<@U…>`) or a link."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def unescape(text: str) -> str:
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def split_message(text: str, limit: int = MESSAGE_MAX) -> list[str]:
    """`text` as messages of at most `limit` characters, cut at a paragraph,
    a line or a space where one is near. Raises when it would take more
    than `MAX_PARTS`."""
    text = text.strip()
    if not text:
        raise SlackError("`text` is required.", reason="invalid")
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
        raise SlackError(
            f"The text is too long: it would take {len(parts)} messages and at most "
            f"{MAX_PARTS} are sent. Shorten it, or upload it as a file.",
            reason="invalid",
        )
    return parts


@dataclass(frozen=True)
class Bot:
    user_id: str
    bot_id: str
    name: str
    team: str


class Client:
    """One bot token's calls. Every failure is a `SlackError`."""

    def __init__(self, token: str) -> None:
        self._token = token.strip()
        if not self._token:
            raise SlackError(
                "No bot token is set. Choose a Slack bot login for this agent.", reason="auth"
            )
        if not self._token.startswith("xoxb-"):
            raise SlackError(
                "This is not a bot token. Use the Bot User OAuth Token of your Slack app "
                "(OAuth & Permissions), which starts with xoxb-.",
                reason="auth",
            )
        self._bot: Bot | None = None
        self._http: httpx.AsyncClient | None = None
        #: The transport the connection pool was opened on (the tests swap it).
        self.opened_on: Any = None

    def _client(self) -> httpx.AsyncClient:
        """One connection pool for all of this client's calls: a poll, or a
        bridge process, reuses its connections. Redirects are never followed
        by it (`_download` follows a file's by hand). Closed by `aclose`
        (or `async with`)."""
        if self._http is None or self.opened_on is not transport:
            self._http = httpx.AsyncClient(
                timeout=TIMEOUT, transport=transport, follow_redirects=False
            )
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

    async def _send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """One HTTP request. A 429 is waited out and tried again while the
        waits stay within `MAX_RATE_LIMIT_WAIT` seconds together; past that
        it is an error that says how long Slack asked to wait."""
        waited = 0.0
        while True:
            try:
                response = await self._client().request(method, url, **kwargs)
            except httpx.TimeoutException:
                raise SlackError(
                    "Slack did not answer in time. Try again.", reason="unreachable"
                ) from None
            except httpx.HTTPError as exc:
                raise SlackError(
                    f"Slack is not reachable ({type(exc).__name__}).", reason="unreachable"
                ) from None
            if response.status_code != 429:
                return response
            try:
                wait = max(float(response.headers.get("Retry-After", "1")), 0.05)
            except ValueError:
                wait = 1.0
            if waited + wait > MAX_RATE_LIMIT_WAIT:
                raise SlackError(
                    f"Slack is rate limiting this app; it asked to wait {wait:.0f} seconds. "
                    "Try again later.",
                    reason="unreachable",
                )
            waited += wait
            await sleep(wait)

    async def call(self, method: str, **params: Any) -> dict[str, Any]:
        """One Web API method; its answer when `ok`, else a `SlackError`."""
        data = {k: v for k, v in params.items() if v is not None and v != ""}
        response = await self._send(
            "POST",
            f"{API}/{method}",
            data=data,
            headers={"Authorization": f"Bearer {self._token}"},
        )
        if response.status_code >= 500:
            raise SlackError(f"Slack has a problem (HTTP {response.status_code}). Try again later.")
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise SlackError(f"Slack did not answer as expected (HTTP {response.status_code}).")
        if body.get("ok"):
            return body
        refusal = self._refusal(method, body)
        refusal.code = one_line(body.get("error"), 80)
        raise refusal

    def _refusal(self, method: str, body: Mapping[str, Any]) -> SlackError:
        error = one_line(body.get("error") or "unknown_error", 80)
        if error in _AUTH_ERRORS:
            return SlackError(
                "Slack refused the bot token. Copy the Bot User OAuth Token again from your "
                "Slack app (OAuth & Permissions) into the login; reinstall the app if it "
                "was removed from the workspace.",
                reason="auth",
            )
        if error == "missing_scope":
            needed = one_line(body.get("needed"), 200)
            return SlackError(
                f"The Slack app lacks a scope for {method}"
                + (f": add {needed}" if needed else "")
                + " under OAuth & Permissions -> Bot Token Scopes, then reinstall the app "
                "to the workspace.",
                reason="invalid",
            )
        if error in ("not_in_channel", "channel_not_found"):
            return SlackError(
                "The bot is not in that conversation, or it does not exist. Invite the bot "
                "to the channel first (/invite @bot).",
                reason="invalid",
            )
        if error in ("ratelimited", "rate_limited"):
            return SlackError(
                "Slack is rate limiting this app. Try again later.", reason="unreachable"
            )
        if error in ("message_not_found", "thread_not_found"):
            return SlackError("Slack does not know that message.", reason="invalid")
        if error in ("cant_update_message", "cant_delete_message"):
            return SlackError("Slack only lets the bot change its own messages.", reason="invalid")
        if error == "msg_too_long":
            return SlackError("The text is too long for Slack.", reason="invalid")
        if error == "is_archived":
            return SlackError("That channel is archived.", reason="invalid")
        if error in ("user_not_found", "users_not_found", "user_disabled", "cannot_dm_bot"):
            return SlackError(
                "That user cannot be reached (unknown, deactivated or a bot).", reason="invalid"
            )
        if error == "already_reacted":
            return SlackError("The bot already reacted with that emoji.", reason="invalid")
        if error == "invalid_name":
            return SlackError("`emoji` must be an emoji's name, like thumbsup.", reason="invalid")
        # An unknown code is not known to be the caller's mistake: no reason,
        # so nobody treats an outage as "this does not exist".
        return SlackError(f"Slack rejected {method}: {self.scrub(error)}")

    # --- who and where ----------------------------------------------------

    async def me(self) -> Bot:
        if self._bot is None:
            who = await self.call("auth.test")
            self._bot = Bot(
                user_id=str(who.get("user_id") or ""),
                bot_id=str(who.get("bot_id") or ""),
                name=one_line(who.get("user") or "bot", 100),
                team=one_line(who.get("team"), 100),
            )
        return self._bot

    def known_as(self, bot: Bot) -> None:
        """Skip `auth.test`: the poller remembers who the token is."""
        self._bot = bot

    async def user(self, value: str) -> dict[str, Any]:
        found = await self.call("users.info", user=user_id(value))
        return _user(found.get("user") or {})

    async def conversations(
        self, types: str, limit: int = 200
    ) -> tuple[list[dict[str, Any]], bool]:
        """The conversations of `types` the bot is a member of, and whether
        the list was cut at `limit`."""
        out: list[dict[str, Any]] = []
        cursor = ""
        for _page in range(MAX_PAGES):
            body = await self.call(
                "users.conversations",
                types=types,
                exclude_archived="true",
                limit=200,
                cursor=cursor,
            )
            for raw in body.get("channels") or []:
                if len(out) >= limit:
                    return out, True
                out.append(dict(raw))
            cursor = str((body.get("response_metadata") or {}).get("next_cursor") or "")
            if not cursor:
                return out, False
        return out, True

    async def channels(self, limit: int = 200) -> tuple[list[dict[str, Any]], bool]:
        listed, truncated = await self.conversations("public_channel,private_channel", limit)
        return (
            [
                {
                    "id": str(raw.get("id") or ""),
                    "name": one_line(raw.get("name"), 100),
                    "private": bool(raw.get("is_private")),
                }
                for raw in listed
            ],
            truncated,
        )

    async def dm_channel(self, value: str) -> str:
        opened = await self.call("conversations.open", users=user_id(value))
        return str((opened.get("channel") or {}).get("id") or "")

    # --- reading ----------------------------------------------------------

    async def history(
        self, channel: str, *, limit: int = PAGE, oldest: str = "", latest: str = ""
    ) -> tuple[list[dict[str, Any]], bool]:
        """A conversation's top-level messages, newest first, and whether
        more were left out. With `oldest`, every newer message up to
        `MAX_PAGES` pages."""
        found: list[dict[str, Any]] = []
        cursor = ""
        for _page in range(MAX_PAGES if oldest else 1):
            body = await self.call(
                "conversations.history",
                channel=channel_id(channel),
                limit=max(1, min(int(limit), 100)),
                oldest=oldest,
                latest=latest,
                cursor=cursor,
            )
            found += [dict(m) for m in body.get("messages") or []]
            cursor = str((body.get("response_metadata") or {}).get("next_cursor") or "")
            if not body.get("has_more") or not cursor:
                return found, bool(body.get("has_more"))
        return found, True

    async def replies(
        self, channel: str, thread: str, *, limit: int = PAGE, oldest: str = ""
    ) -> list[dict[str, Any]]:
        """A thread's messages, oldest first, the parent among them."""
        body = await self.call(
            "conversations.replies",
            channel=channel_id(channel),
            ts=thread,
            limit=max(1, min(int(limit), 100)),
            oldest=oldest,
        )
        return sorted((dict(m) for m in body.get("messages") or []), key=_ts)

    async def lookup(self, wanted: MessageId) -> dict[str, Any]:
        """The message `wanted` names, read back from Slack. Raises when it
        is not there, or when the id's thread part is not the message's real
        thread: a made-up id names nothing, and a message has one id."""
        try:
            if wanted.thread:
                body = await self.call(
                    "conversations.replies",
                    channel=wanted.channel,
                    ts=wanted.thread,
                    oldest=wanted.ts,
                    latest=wanted.ts,
                    inclusive="true",
                    limit=5,
                )
            else:
                body = await self.call(
                    "conversations.history",
                    channel=wanted.channel,
                    oldest=wanted.ts,
                    latest=wanted.ts,
                    inclusive="true",
                    limit=1,
                )
            found = list(body.get("messages") or [])
        except SlackError as exc:
            if exc.reason != "invalid":
                raise
            found = []
        match_ = next((dict(m) for m in found if str(m.get("ts")) == wanted.ts), None)
        if match_ is None or MessageId.of(wanted.channel, match_) != wanted:
            raise SlackError(
                "There is no such message in that conversation (or the bot is not in it). "
                "Use a message id exactly as the new-message event or a read tool gave it.",
                reason="invalid",
            )
        return match_

    async def file(self, value: str) -> tuple[dict[str, Any], bytes]:
        """One file: its details and its bytes, fetched from Slack's own
        file host only and at most `MAX_FILE_BYTES`."""
        info = await self.call("files.info", file=_id(_FILE, value, "file_id", "F0123ABCD"))
        raw = info.get("file") or {}
        details = _file(raw)
        if details["size"] > MAX_FILE_BYTES:
            raise SlackError(
                f"The file is {_size(details['size'])}; at most {_size(MAX_FILE_BYTES)} is "
                "fetched.",
                reason="invalid",
            )
        if raw.get("is_external"):
            # A file hosted elsewhere has a URL of its owner's choosing.
            raise SlackError(
                "That file is not stored on Slack, so it is not fetched.", reason="invalid"
            )
        url = httpx.URL(str(raw.get("url_private_download") or raw.get("url_private") or ""))
        return details, await self._download(url)

    async def _download(self, url: httpx.URL) -> bytes:
        """A file's bytes, read in pieces and cut off at `MAX_FILE_BYTES`
        while reading -- whatever size Slack declared.

        The token goes to a Slack host only (`*.slack.com`, https). Slack's
        documentation says to send it "only to a Slack file host" and does
        not say whether `url_private` redirects, so a redirect is followed
        by hand, at most three times, and only to another Slack host: one
        that points anywhere else ends the download, and the token is never
        sent there."""
        for _hop in range(4):
            if not _slack_url(url):
                raise SlackError(
                    "That file is not stored on Slack, so it is not fetched.", reason="invalid"
                )
            data = bytearray()
            try:
                async with self._client().stream(
                    "GET", url, headers={"Authorization": f"Bearer {self._token}"}
                ) as response:
                    if response.status_code in (301, 302, 303, 307, 308):
                        url = url.join(response.headers.get("location", ""))
                        continue
                    if response.status_code != 200 or "text/html" in response.headers.get(
                        "content-type", ""
                    ):
                        # Slack answers a login page when the token may not read it.
                        raise SlackError(
                            "The file could not be fetched. The app needs the files:read "
                            "scope and the bot must be in a conversation the file was "
                            "shared in.",
                            reason="invalid",
                        )
                    async for chunk in response.aiter_bytes():
                        data.extend(chunk)
                        if len(data) > MAX_FILE_BYTES:
                            raise SlackError(
                                f"The file is larger than {_size(MAX_FILE_BYTES)}.",
                                reason="invalid",
                            )
            except httpx.HTTPError as exc:
                raise SlackError(
                    f"The file could not be fetched ({type(exc).__name__}).",
                    reason="unreachable",
                ) from None
            return bytes(data)
        raise SlackError("The file could not be fetched (too many redirects).", reason="invalid")

    # --- writing ----------------------------------------------------------

    async def send(
        self,
        channel: str,
        text: str,
        *,
        reply_to: MessageId | None = None,
    ) -> dict[str, Any]:
        """Post `text` to a conversation, split into several messages when
        it is long. With `reply_to` the answer goes into that message's
        thread (in a direct message: into the conversation, unless the
        message is in a thread there) -- after reading the message back:
        Slack would post a `thread_ts` that names nothing as a plain
        message, and a reply must never become one. The text is escaped, so
        it mentions nobody."""
        channel = channel_id(channel)
        parts = split_message(text)
        thread = await self._thread_for(channel, reply_to)
        ids: list[str] = []
        for part in parts:
            sent = await self.call(
                "chat.postMessage",
                channel=channel,
                text=escape(part),
                thread_ts=thread,
                unfurl_links="false",
                unfurl_media="false",
            )
            ids.append(str(MessageId(channel, thread, str(sent.get("ts") or ""))))
        return {"channel_id": channel, "message_ids": ids, "messages": len(ids)}

    async def _thread_for(self, channel: str, reply_to: MessageId | None) -> str:
        if reply_to is None:
            return ""
        if reply_to.channel != channel:
            raise SlackError(
                "That message is in another conversation, so nothing was posted.",
                reason="invalid",
            )
        raw = await self.lookup(reply_to)
        root = str(raw.get("thread_ts") or "")
        if channel.startswith("D") and (not root or root == reply_to.ts):
            return ""  # a direct message is answered in the conversation itself
        return root or reply_to.ts

    async def _own(self, wanted: MessageId, verb: str) -> None:
        raw = await self.lookup(wanted)
        bot = await self.me()
        mine = str(raw.get("user") or "") == bot.user_id or (
            bot.bot_id and str(raw.get("bot_id") or "") == bot.bot_id
        )
        if not mine:
            raise SlackError(
                f"Only the bot's own messages can be {verb}; this one was written by "
                "somebody else.",
                reason="invalid",
            )

    async def edit(self, wanted: MessageId, text: str) -> dict[str, Any]:
        text = text.strip()
        if not text or len(text) > MESSAGE_MAX:
            raise SlackError(
                f"`text` must be 1 to {MESSAGE_MAX} characters to edit a message.",
                reason="invalid",
            )
        await self._own(wanted, "edited")
        await self.call("chat.update", channel=wanted.channel, ts=wanted.ts, text=escape(text))
        return {"message_id": str(wanted), "edited": True}

    async def delete(self, wanted: MessageId) -> dict[str, Any]:
        await self._own(wanted, "deleted")
        await self.call("chat.delete", channel=wanted.channel, ts=wanted.ts)
        return {"message_id": str(wanted), "deleted": True}

    async def react(self, wanted: MessageId, emoji: str) -> dict[str, Any]:
        name = emoji
        if not _EMOJI.fullmatch(name):
            raise SlackError(
                "`emoji` must be an emoji's name without colons, like thumbsup or "
                "white_check_mark.",
                reason="invalid",
            )
        await self.call("reactions.add", channel=wanted.channel, timestamp=wanted.ts, name=name)
        return {"message_id": str(wanted), "reacted": name}

    async def upload(
        self,
        channel: str,
        file: tuple[str, bytes, str],
        *,
        text: str = "",
        reply_to: MessageId | None = None,
    ) -> dict[str, Any]:
        """Share a file in a conversation: an upload URL from Slack, the
        bytes to it, then the share. As a reply only into the thread of a
        message that is there (`send`)."""
        channel = channel_id(channel)
        name, data, _mime = file
        if text and len(text) > MESSAGE_MAX:
            raise SlackError(
                f"The text with a file is at most {MESSAGE_MAX} characters.", reason="invalid"
            )
        thread = await self._thread_for(channel, reply_to)
        ticket = await self.call("files.getUploadURLExternal", filename=name, length=len(data))
        url = httpx.URL(str(ticket.get("upload_url") or ""))
        if not _slack_url(url):
            raise SlackError("Slack named an upload address that is not Slack's.")
        stored = await self._send("POST", str(url), content=data)
        if stored.status_code != 200:
            raise SlackError(f"Slack did not take the file (HTTP {stored.status_code}).")
        file_id = str(ticket.get("file_id") or "")
        await self.call(
            "files.completeUploadExternal",
            files=json.dumps([{"id": file_id, "title": name}]),
            channel_id=channel,
            thread_ts=thread,
            initial_comment=escape(text) if text else "",
        )
        return {"channel_id": channel, "file_id": file_id, "name": name}


def _slack_host(host: str) -> bool:
    return host == "slack.com" or host.endswith(".slack.com")


def _slack_url(url: httpx.URL) -> bool:
    """A URL the token (or a file) may go to: https, a Slack host, and the
    default port only."""
    return url.scheme == "https" and _slack_host(url.host) and url.port in (None, 443)


def _ts(raw: Mapping[str, Any]) -> tuple[int, int]:
    return _stamp(str(raw.get("ts") or "0.0"))


def _stamp(ts: str) -> tuple[int, int]:
    """A `ts` as numbers that order like time."""
    seconds, _, fraction = ts.partition(".")
    try:
        return int(seconds or 0), int((fraction or "0").ljust(6, "0")[:9])
    except ValueError:
        return 0, 0


def _user(raw: Mapping[str, Any]) -> dict[str, Any]:
    profile = raw.get("profile") or {}
    name = profile.get("display_name") or profile.get("real_name") or raw.get("real_name")
    return {
        "id": str(raw.get("id") or ""),
        "display_name": one_line(name or raw.get("name") or "unknown", 100),
        "username": one_line(raw.get("name"), 100),
        "bot": bool(raw.get("is_bot")),
    }


def _file(raw: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": str(raw.get("id") or ""),
        "name": one_line(raw.get("name") or raw.get("title") or "file", 200),
        "type": one_line(raw.get("mimetype") or "application/octet-stream", 100),
        "size": int(raw.get("size") or 0),
    }


def _from_bot(raw: Mapping[str, Any]) -> bool:
    return bool(raw.get("bot_id")) or raw.get("subtype") == "bot_message"


def shape_message(channel: str, raw: Mapping[str, Any]) -> dict[str, Any]:
    """A message as the tools hand it on: compact, and its text cut."""
    text = unescape(str(raw.get("text") or ""))
    this = MessageId.of(channel, raw)
    out: dict[str, Any] = {
        "id": str(this),
        "author": {"id": str(raw.get("user") or raw.get("bot_id") or ""), "bot": _from_bot(raw)},
        "ts": this.ts,
        "text": text[:MAX_TEXT_CHARS],
    }
    if len(text) > MAX_TEXT_CHARS:
        out["text_truncated"] = True
    if raw.get("edited"):
        out["edited"] = True
    if this.thread:
        out["thread_id"] = str(MessageId(channel, "", this.thread))
    elif raw.get("reply_count"):
        out["thread_id"] = str(this)
        out["replies"] = int(raw.get("reply_count") or 0)
    files = [_file(f) for f in raw.get("files") or []][:20]
    if files:
        out["attachments"] = files
    return out


def file_argument(value: Any) -> tuple[str, bytes, str]:
    """The file core put in place of a run-file id (`x-oc8-file`): its name,
    bytes and type."""
    if not isinstance(value, dict) or not value.get("content_base64"):
        raise SlackError(
            "`file` must be the id of a file of this run (from a tool that returned one, "
            "or write_output_file).",
            reason="invalid",
        )
    try:
        data = base64.b64decode(str(value["content_base64"]), validate=True)
    except (binascii.Error, ValueError):
        raise SlackError("The file could not be read.", reason="invalid") from None
    if not data:
        raise SlackError("The file is empty.", reason="invalid")
    if len(data) > MAX_FILE_BYTES:
        raise SlackError(
            f"The file is {_size(len(data))}; at most {_size(MAX_FILE_BYTES)} is uploaded.",
            reason="invalid",
        )
    name = one_line(value.get("name") or "file", 200).replace("/", "_") or "file"
    return name, data, one_line(value.get("mime_type") or "application/octet-stream", 100)


# --- the "new message" trigger ----------------------------------------------------


def _listed(value: Any) -> list[str]:
    return [str(i) for i in value] if isinstance(value, list) else str(value or "").split(",")


def _channels(value: Any) -> list[str]:
    """A setting's channel ids: only exact ids count (`_misspelt` names the
    rest), so a setting and a tool name a channel the same way."""
    return list(dict.fromkeys(i for i in _listed(value) if _CHANNEL.fullmatch(i)))


def _users(value: Any) -> list[str]:
    return list(dict.fromkeys(i for i in _listed(value) if _USER.fullmatch(i)))


def _misspelt(config: Mapping[str, Any]) -> list[str]:
    """Why entries of the trigger's lists are ignored: they are no ids."""
    notes = []
    for key, pattern, example in (
        ("channels", _CHANNEL, "C0123ABCD"),
        ("ignore_from", _USER, "U0123ABCD"),
    ):
        for item in _listed(config.get(key)):
            if item and not pattern.fullmatch(item):
                notes.append(
                    f"the setting {key} holds {item[:40]!r}, which is no id like "
                    f"{example}: it is ignored"
                )
    return notes


def _on(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip():
        return value.strip().lower() != "false"
    return default


def merge(configs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Several triggers' settings as the one config a poll covers them all
    with: every channel any of them watches, direct messages when any wants
    them, and the triggers' own settings as `rules`, so the poll can leave
    out what none of them wants."""
    channels: list[str] = []
    for config in configs:
        channels += [c for c in _channels(config.get("channels")) if c not in channels]
    return {
        "channels": channels,
        "direct_messages": any(_on(c.get("direct_messages"), True) for c in configs),
        "rules": [dict(c) for c in configs],
    }


def match(config: Mapping[str, Any], payload: Mapping[str, Any]) -> bool:
    """Whether a trigger with these settings wants this message: a direct
    message to the bot unless `direct_messages` is off, or a message in a
    channel it watches -- there only one that mentions the bot unless
    `only_mentions` is off -- that passes its text filter and is not from a
    user it ignores."""
    if str(payload.get("author_id") or "") in _users(config.get("ignore_from")):
        return False
    wanted = str(config.get("contains") or "").strip().lower()
    if wanted and wanted not in str(payload.get("text") or "").lower():
        return False
    if payload.get("is_dm"):
        return _on(config.get("direct_messages"), True)
    if payload.get("channel_id") not in _channels(config.get("channels")):
        return False
    return bool(payload.get("mentions_bot")) or not _on(config.get("only_mentions"), True)


def check(config: Mapping[str, Any]) -> str | None:
    """Why a trigger's settings are refused as a whole: one that watches
    nothing would never start the agent, and say nothing about it."""
    if not _channels(config.get("channels")) and not _on(config.get("direct_messages"), True):
        return (
            "Choose at least one channel to watch, or switch direct messages on: with "
            "neither, this trigger would never fire."
        )
    return None


def render_summary(payload: Mapping[str, Any]) -> str:
    """The plain text the agent's run receives for a new message: where it
    came from, the id the tools take, who wrote it, its files, and last its
    text, every line quoted with "> ". Every value above the text is one
    line and cut, so nothing a message says can pass for one of them."""
    where = (
        "Direct message"
        if payload.get("is_dm")
        else f"#{one_line(payload.get('channel_name') or 'channel', 100)}"
    )
    if payload.get("thread_id"):
        where += " (in a thread)"
    lines = [
        f"Platform: Slack ({one_line(payload.get('team'), 100)}), through the bot "
        f"{one_line(payload.get('bot_name'), 100)}",
        f"Where: {where}",
        f"Message id: {one_line(payload.get('message_id'), 80)}",
        "To answer, call slack_reply with this message id; the answer appears in the same "
        "place, in the message's thread.",
        f"From: {one_line(payload.get('author_name'), 100)} "
        f"(user id {one_line(payload.get('author_id'), 30)})",
    ]
    if payload.get("mentions_bot"):
        lines.append("The message mentions the bot.")
    listed = payload.get("attachments") or []
    if listed:
        lines += ["", "Files (fetch one with slack_get_attachment):"]
        for item in listed[:10]:
            lines.append(
                f"- file id {one_line(item.get('id'), 30)}: {one_line(item.get('name'), 200)} "
                f"({one_line(item.get('type'), 100)}, {_size(int(item.get('size') or 0))})"
            )
    text = str(payload.get("text") or "")
    if payload.get("text_truncated"):
        lines += ["", f"(Text truncated: showing the first {MAX_TEXT_CHARS:,} characters.)"]
    quoted = [f"> {line}" if line else ">" for line in text.splitlines()]
    lines += ["", "Text:", *quoted] if quoted else ["", "Text: (none)"]
    return "\n".join(lines)


def _later(a: str, b: str) -> bool:
    return _stamp(a) > _stamp(b)


def _now() -> str:
    return f"{clock():.6f}"


async def poll(
    client: Client, config: Mapping[str, Any], cursor: Mapping[str, Any] | None
) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    """`(next_cursor, events, skipped)` for the messages that arrived in what
    `config` watches: its `channels`, the bot's direct messages when
    `direct_messages` is on, and the threads a recent event happened in.
    Each event is `{delivery_id, payload, summary}`.

    The cursor keeps a position (`ts`) per conversation and per followed
    thread, who the bot is, and names it looked up. A conversation without
    a position starts from the moment it became watched, never earlier: a
    channel from now (the first poll, a channel added to a trigger, one the
    bot was invited to later), direct messages from when they were switched
    on (`dm_since`); a direct-message conversation that appears while they
    are watched is read from then, so the first message somebody writes to
    the bot is not lost. A conversation that cannot be read is named in
    `skipped` and forgotten, and the rest is still polled. Never an
    event for the bot's own messages, another bot's or an app's, a system
    message, or an edit (an edited message keeps its `ts`).

    Slack's history has only a channel's top-level messages. A message
    that fired is therefore followed into its thread for `THREAD_SECONDS`:
    replies there are read with `conversations.replies`, for the newest
    `MAX_THREADS` such threads. A reply in a thread nothing fired in is not
    seen.

    `config["rules"]` (from `merge`) are the settings of the triggers this
    poll serves; a message none of them wants is passed over without using
    up the poll's budget. Bounds: `MAX_WATCHED` history reads a poll --
    watched channels first, then direct-message conversations in turn, so
    with more of them than that each is read every few polls (named in
    `skipped` and logged) -- and `MAX_EVENTS_PER_POLL` events; what is left
    comes with the next poll."""
    previous = cursor if isinstance(cursor, Mapping) else {}
    positions: dict[str, str] = {
        str(k): str(v) for k, v in dict(previous.get("channels") or {}).items()
    }
    threads: dict[str, str] = {
        str(k): str(v) for k, v in dict(previous.get("threads") or {}).items()
    }
    users: dict[str, str] = {str(k): str(v) for k, v in dict(previous.get("users") or {}).items()}
    started = str(previous.get("started") or "") or _now()
    lost: set[str] = set()
    rules = [r for r in config.get("rules") or [config] if isinstance(r, Mapping)]
    skipped: list[str] = list(dict.fromkeys(n for rule in rules for n in _misspelt(rule)))
    known = previous.get("bot")
    if isinstance(known, Mapping) and known.get("user_id"):
        client.known_as(
            Bot(
                str(known["user_id"]),
                str(known.get("bot_id") or ""),
                str(known.get("name") or "bot"),
                str(known.get("team") or ""),
            )
        )
    bot = await client.me()

    wants_dms = _on(config.get("direct_messages"), True)
    types = "public_channel,private_channel" + (",im" if wants_dms else "")
    member_of, cut = await client.conversations(types, limit=400)
    if cut:
        skipped.append("the bot is in more conversations than one poll lists; some are left out")
    names = {
        str(c.get("id")): one_line(c.get("name"), 100) for c in member_of if not c.get("is_im")
    }
    ims = sorted(str(c.get("id")) for c in member_of if c.get("is_im"))

    watched: list[str] = []
    for channel in _channels(config.get("channels")):
        if channel in names:
            watched.append(channel)
        else:
            skipped.append(f"the bot is not in channel {channel}: invite it there (/invite)")
    if len(watched) > MAX_WATCHED:
        note = f"{len(watched)} channels to watch; only {MAX_WATCHED} are read per poll"
        logger.warning("slack poll truncated: %s", note)
        skipped.append(note)
        watched = watched[:MAX_WATCHED]
    # Direct messages take what the channels leave of the budget, in turn.
    room = MAX_WATCHED - len(watched)
    offset = int(previous.get("im_offset") or 0) % max(len(ims), 1)
    turn = (ims[offset:] + ims[:offset])[:room] if wants_dms else []
    if wants_dms and len(ims) > room:
        note = (
            f"{len(ims)} direct-message conversations; {len(turn)} are read per poll, "
            "each in its turn"
        )
        logger.info("slack poll truncated: %s", note)
        skipped.append(note)
    next_offset = (offset + len(turn)) % max(len(ims), 1) if len(ims) > room else 0

    # Whatever becomes watched later starts from the moment it became
    # watched, never from an older baseline: a channel newly watched (or
    # newly joined) from now, and direct messages from when they were
    # switched on (`dm_since`) -- a trigger that turns them on in a poll that
    # has run for weeks must not be handed weeks of old messages.
    dm_since = str(previous.get("dm_since") or "") if wants_dms else ""
    newly_on = wants_dms and not dm_since
    if newly_on:
        dm_since = _now()
    for channel in watched:
        positions.setdefault(channel, _now())
    for channel in ims:
        if newly_on:
            positions[channel] = dm_since  # an older position is from another time
        # A conversation that appears while direct messages are watched is
        # somebody writing to the bot for the first time: read from when
        # they became watched, so that first message is not lost.
        positions.setdefault(channel, dm_since)

    events: list[dict[str, Any]] = []
    seen: set[str] = set()
    state = {"full": False}

    async def author_name(user: str) -> str:
        if user not in users:
            try:
                users[user] = (await client.user(user))["display_name"]
            except SlackError as exc:
                if exc.reason != "invalid":
                    raise
                users[user] = user
            while len(users) > 100:
                users.pop(next(iter(users)))
        return users[user]

    async def consider(channel: str, raw: Mapping[str, Any]) -> None:
        """One new message: an event when a trigger wants it."""
        this = MessageId.of(channel, raw)
        if str(this) in seen:
            return
        seen.add(str(this))
        author = str(raw.get("user") or "")
        if author == bot.user_id or (bot.bot_id and raw.get("bot_id") == bot.bot_id):
            return  # its own: not worth a note
        if _from_bot(raw):
            skipped.append("a message from another bot or app (bots are not answered)")
            return
        if raw.get("subtype") not in (None, "file_share", "thread_broadcast") or not author:
            return  # joins, renames and other system messages
        text = unescape(str(raw.get("text") or ""))
        is_dm = channel.startswith("D")
        payload: dict[str, Any] = {
            "platform": "slack",
            "team": bot.team,
            "bot_id": bot.user_id,
            "bot_name": bot.name,
            "channel_id": channel,
            "channel_name": names.get(channel, ""),
            "is_dm": is_dm,
            "message_id": str(this),
            "thread_id": str(MessageId(channel, "", this.thread)) if this.thread else "",
            "author_id": author,
            "author_name": author,
            "mentions_bot": f"<@{bot.user_id}>" in text,
            "text": text[:MAX_TEXT_CHARS],
            "text_truncated": len(text) > MAX_TEXT_CHARS,
            "ts": this.ts,
            "attachments": [_file(f) for f in raw.get("files") or []][:10],
        }
        if not any(match(rule, payload) for rule in rules):
            return
        payload["author_name"] = await author_name(author)
        events.append(
            {
                # A `ts` is unique within its conversation.
                "delivery_id": f"{channel}:{this.ts}",
                "payload": payload,
                "summary": render_summary(payload),
            }
        )
        if not is_dm:
            # Follow the conversation into its thread.
            threads[f"{channel}:{this.root}"] = this.ts

    async def read(key: str, channel: str, fetch: Callable[[str], Awaitable[Any]]) -> None:
        """Everything newer than a position, oldest first, up to the poll's
        budget; the position moves to the last message dealt with."""
        store = threads if ":" in key else positions
        last = store[key]
        try:
            found = await fetch(last)
        except SlackError as exc:
            # Forgotten only when Slack says this conversation is gone for
            # the bot. An outage, a rate limit, a token problem or a code
            # we do not know fails the whole poll instead: core keeps the
            # cursor as it was and nothing written meanwhile is lost.
            if exc.code not in _GONE:
                raise
            skipped.append(f"conversation {channel} cannot be read: {exc}")
            # Forgotten: when it can be read again it starts from then.
            lost.add(key)
            return
        for raw in sorted(found, key=_ts):
            ts = str(raw.get("ts") or "")
            if not _later(ts, last):
                continue
            if len(events) >= MAX_EVENTS_PER_POLL:
                state["full"] = True
                note = (
                    f"more than {MAX_EVENTS_PER_POLL} new messages; the rest follow with "
                    "the next poll"
                )
                logger.info("slack poll truncated: %s", note)
                skipped.append(note)
                break
            await consider(channel, raw)
            last = ts
        store[key] = last

    if cursor is not None:
        for channel in [*watched, *turn]:
            if state["full"]:
                break

            async def newer(last: str, channel: str = channel) -> list[dict[str, Any]]:
                found, more = await client.history(channel, oldest=last)
                if more:
                    note = (
                        f"more new messages in {channel} than one poll reads; the oldest "
                        "of them were left out"
                    )
                    logger.warning("slack poll truncated: %s", note)
                    skipped.append(note)
                return found

            await read(channel, channel, newer)
        horizon = clock() - THREAD_SECONDS
        followed = sorted(
            (k for k, v in threads.items() if _stamp(v)[0] >= horizon and k.split(":")[0] in names),
            key=lambda k: _stamp(threads[k]),
            reverse=True,
        )[:MAX_THREADS]
        threads = {k: threads[k] for k in followed}
        for key in followed:
            if state["full"]:
                break
            channel, root = key.split(":", 1)

            async def replies(
                last: str, channel: str = channel, root: str = root
            ) -> list[dict[str, Any]]:
                return await client.replies(channel, root, oldest=last)

            await read(key, channel, replies)

    listed = set(names) | set(ims)
    next_cursor = {
        "v": 1,
        "started": started,
        "bot": {"user_id": bot.user_id, "bot_id": bot.bot_id, "name": bot.name, "team": bot.team},
        "channels": {
            k: v
            for k, v in positions.items()
            if k in (set(watched) | (set(ims) if wants_dms else set())) - lost
        },
        "threads": {
            k: v for k, v in threads.items() if k.split(":")[0] in listed and k not in lost
        },
        "users": users,
        "im_offset": next_offset,
    }
    if dm_since:
        next_cursor["dm_since"] = dm_since
    return next_cursor, ([] if cursor is None else events), skipped


async def channel_options(client: Client) -> list[dict[str, str]]:
    """The channels the bot is in, for the trigger's `channels` setting."""
    listed, _truncated = await client.channels(limit=200)
    return [
        {"value": c["id"], "label": f"#{c['name']}" + (" (private)" if c["private"] else "")}
        for c in listed
    ]


async def check_login(client: Client) -> Bot:
    """The connection test: the token is a bot's and Slack accepts it."""
    return await client.me()
