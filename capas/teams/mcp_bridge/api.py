"""Microsoft Teams through the Bot Framework and Microsoft Graph: everything
this capa knows about Teams.

Used from two places. The bridge (`tools.py`) calls it with the bot's app id,
client secret and tenant that core put in its environment; core's process
loads this file by path (`events/source.py`, `credential.py`) for the
webhook's parsing, the connection test and the trigger's channel choices. It
needs only `httpx` and the standard library.

Where a token goes. The app mints two client-credentials tokens from the
same registration, in its own tenant (single-tenant): one for the Bot
Framework Connector (`https://api.botframework.com/.default`) and one for
Microsoft Graph (`https://graph.microsoft.com/.default`). The Bot Framework
token is sent only to the Teams Connector host `smba.trafficmanager.net`
(`allowed_service_url`), the Graph token only to
graph.microsoft.com. A file is downloaded from a SharePoint host Graph
itself redirected to, without any token.

What the official documentation says, checked 2026-12 (learn.microsoft.com:
bot-framework rest-api-reference and rest-api-authentication; teams
platform: send proactive messages, channel and group conversations, format
your bot messages, resource-specific consent; graph: chatMessage get/list,
channel filesFolder, driveItem upload and createUploadSession, shares):

* A conversation is posted to with `POST {serviceUrl}/v3/conversations/
  {conversationId}/activities`, a reply with `.../activities/{activityId}`
  and `replyToId`; in a channel the thread is part of the conversation id
  (`19:...@thread.tacv2;messageid=<root>`). A new channel post or a 1:1
  conversation is created with `POST {serviceUrl}/v3/conversations`. An
  activity is edited with PUT and deleted with DELETE on its own URL.
* Without a stored `serviceUrl`, the global `https://smba.trafficmanager.net/
  teams/` reaches every public-cloud tenant (proactive messages). The bridge
  uses it, because it cannot read what the webhook stored (see
  `events/source.py`).
* A bot can start a 1:1 conversation only with a person who has the app
  installed in personal scope.
* A mention is `<at>name</at>` in the text plus a `mention` entity.
* Graph reads channel messages with the RSC permission
  `ChannelMessage.Read.Group` and chat messages with `ChatMessage.Read.Chat`,
  granted where the app is installed; a team must be named by its Microsoft
  365 group id (the Connector's `GET /v3/teams/{id}` gives it).
* A bot cannot add a reaction: there is no tool for it.
* A 429 carries `Retry-After` in seconds.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import html
import logging
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

logger = logging.getLogger(__name__)

APP_ID_ENV = "TEAMS_APP_ID"
APP_PASSWORD_ENV = "TEAMS_APP_PASSWORD"
TENANT_ENV = "TEAMS_TENANT_ID"

TOKEN_URL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
BOT_SCOPE = "https://api.botframework.com/.default"
GRAPH_SCOPE = "https://graph.microsoft.com/.default"
GRAPH = "https://graph.microsoft.com/v1.0"
#: The public cloud's global Connector address for proactive messages.
DEFAULT_SERVICE_URL = "https://smba.trafficmanager.net/teams/"
#: The only hosts the Bot Framework token may go to, and the only `serviceUrl`
#: an inbound activity may name: the Teams Connector of Microsoft's public
#: cloud. `serviceUrl` arrives in an unsigned body; the webhook checks it
#: against the token's own claim, and every outbound call checks it here.
#: Other Bot Framework channels (Web Chat, Direct Line, under
#: *.botframework.com) are not Teams and are refused. The US government
#: clouds (GCC, GCC High, DoD) have Connector hosts of their own and are not
#: supported: the bridge posts through the public cloud's global address.
SERVICE_HOSTS = ("smba.trafficmanager.net",)
#: Where Graph sends a file download (a pre-authenticated URL, no token).
_DOWNLOAD_SUFFIXES = (".sharepoint.com",)

TIMEOUT = 20.0
#: Characters per message; a longer text is split (`split_message`).
MESSAGE_MAX = 4000
#: The most messages one call posts.
MAX_PARTS = 10
#: The most seconds a call waits out 429s in total.
MAX_RATE_LIMIT_WAIT = 10.0
MAX_FILE_BYTES = 25 * 1024 * 1024
#: Graph's simple upload takes at most 4 MB; larger goes through a session.
SIMPLE_UPLOAD_BYTES = 4 * 1024 * 1024
MAX_TEXT_CHARS = 4000
MAX_TOP = 50
MAX_FACTS = 20
MAX_BUTTONS = 6
MAX_MENTIONS = 10
#: How deep below its conversation's files folder a file is looked for.
MAX_FOLDER_DEPTH = 12
#: The OneDrive folder Teams keeps files sent in a chat in, by the names it
#: has in English and German tenants (a path, resolved to an item id).
CHAT_FILES_FOLDERS = ("Microsoft Teams Chat Files", "Microsoft Teams-Chatdateien")
#: Refresh a token this long before it expires.
TOKEN_MARGIN_SECONDS = 120

# Ids are checked, never trimmed or rewritten: core keys its one-per-target
# rule on the argument as the model wrote it.
_GUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
#: A Teams thread id: a channel (`@thread.tacv2`, older `@thread.skype`) or a
#: group chat (`@thread.v2`), or a 1:1 chat's Graph id (`@unq.gbl.spaces`).
_THREAD = re.compile(
    r"19:[A-Za-z0-9_\-.]{1,200}@(thread\.tacv2|thread\.skype|thread\.v2|unq\.gbl\.spaces)"
)
_CHANNEL_THREAD = re.compile(r"19:[A-Za-z0-9_\-.]{1,200}@(thread\.tacv2|thread\.skype)")
_CHAT_THREAD = re.compile(r"19:[A-Za-z0-9_\-.]{1,200}@(thread\.v2|unq\.gbl\.spaces)")
#: A 1:1 conversation's Bot Framework id.
_PERSONAL = re.compile(r"a:[A-Za-z0-9_\-.]{1,300}")
_MESSAGE = re.compile(r"[0-9]{1,20}")
#: A Bot Framework user id (29:...) or an Entra object id.
_USER = re.compile(r"(29:[A-Za-z0-9_\-.]{1,300}|8:orgid:[0-9a-fA-F\-]{36})")
_FILE = re.compile(r"[A-Za-z0-9_\-.:=+/]{1,600}")
_CONTROL = re.compile("[\\x00-\\x1f\\x7f\\u2028\\u2029]")
_TAG = re.compile(r"<[^>]{0,2000}>")
_BREAK = re.compile(r"<\s*(br\s*/?|/p|/div|/li)\s*>", re.IGNORECASE)
_HOSTED = re.compile(r"hostedContents/([A-Za-z0-9_\-=+]{1,600})/\$value")

#: Swapped for an `httpx.MockTransport` by the tests; None is the network.
transport: httpx.AsyncBaseTransport | None = None
#: Swapped by the tests so a rate-limit wait takes no time.
sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
#: Swapped by the tests.
clock: Callable[[], float] = time.time


class TeamsError(RuntimeError):
    """A failure worded for the agent and the operator: our own text, never
    Microsoft's, never a token or the secret. `reason` is core's credential
    check vocabulary (auth, invalid, unreachable)."""

    def __init__(self, message: str, *, reason: str | None = None, status: int = 0) -> None:
        super().__init__(message)
        self.reason = reason
        self.status = status


# --- ids and text -----------------------------------------------------------


def one_line(value: Any, limit: int = 200) -> str:
    """Text from Teams as one line, cut: nothing a name or a title says can
    add a line to what the model reads."""
    return " ".join(_CONTROL.sub(" ", str(value if value is not None else "")).split())[:limit]


def _id(pattern: re.Pattern[str], value: Any, what: str, example: str) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise TeamsError(f"`{what}` must be an id like {example}.", reason="invalid")
    return value


def team_id(value: Any, what: str = "team_id") -> str:
    if isinstance(value, str) and (_GUID.fullmatch(value) or _CHANNEL_THREAD.fullmatch(value)):
        return value
    raise TeamsError(
        f"`{what}` must be a team id: its group id (a GUID) or its thread id like "
        "19:abc@thread.tacv2, from a message event.",
        reason="invalid",
    )


def channel_id(value: Any, what: str = "channel_id") -> str:
    return _id(_CHANNEL_THREAD, value, what, "19:abc@thread.tacv2")


def chat_id(value: Any, what: str = "chat_id") -> str:
    return _id(_CHAT_THREAD, value, what, "19:abc@thread.v2")


def message_id(value: Any, what: str = "message_id") -> str:
    return _id(_MESSAGE, value, what, "1700000000000")


def user_id(value: Any, what: str = "user_id") -> str:
    if isinstance(value, str) and (_USER.fullmatch(value) or _GUID.fullmatch(value)):
        return value
    raise TeamsError(
        f"`{what}` must be a Teams user id like 29:1abc... or an Entra object id (a GUID).",
        reason="invalid",
    )


#: How long a reply key for a direct message stays valid.
REPLY_KEY_SECONDS = 24 * 3600
_REPLY_REF = re.compile(r"([0-9]{1,20})~([0-9]{10})~([0-9a-f]{32})")


def _reply_key(secret: str) -> bytes:
    return hmac.new(secret.encode(), b"oc8-teams-reply-key", hashlib.sha256).digest()


def _reply_mac(secret: str, app: str, conversation: str, message: str, expires: int) -> str:
    text = f"{app.lower()}|{conversation}|{message}|{expires}".encode()
    return hmac.new(_reply_key(secret), text, hashlib.sha256).hexdigest()[:32]


def reply_ref(secret: str, app: str, conversation: str, message: str, now: float) -> str:
    """The message id a direct message's event hands the agent:
    `<activity id>~<expiry>~<mac>`. Refused without a secret: an empty key
    would let anyone mint one. Only the webhook (which saw the message
    arrive) and the bridge hold the login's secret, so only a message that
    really came in can be answered in a 1:1 conversation -- the bridge
    cannot read a personal chat back to check it otherwise."""
    if not secret:
        raise TeamsError("No client secret: a reply key cannot be made.", reason="auth")
    expires = int(now) + REPLY_KEY_SECONDS
    return f"{message}~{expires}~{_reply_mac(secret, app, conversation, message, expires)}"


def check_reply_ref(secret: str, app: str, conversation: str, value: Any, now: float) -> str:
    """The activity id of a reply key minted for `conversation`; raises when
    it is not one, is for another conversation, or has expired."""
    if not secret:
        raise TeamsError("No client secret: a reply key cannot be checked.", reason="auth")
    found = _REPLY_REF.fullmatch(value) if isinstance(value, str) else None
    if found is None:
        raise TeamsError(
            "In a direct message the bot can answer only the message that started this "
            "task: pass its message id exactly as the event gave it.",
            reason="invalid",
        )
    message, expires, mac = found.group(1), int(found.group(2)), found.group(3)
    good = _reply_mac(secret, app, conversation, message, expires)
    if not hmac.compare_digest(good, mac) or expires < now:
        raise TeamsError(
            "That message id is not a message this bot received in this direct message "
            "within the last day, so nothing was posted.",
            reason="invalid",
        )
    return message


@dataclass(frozen=True)
class Conversation:
    """A Bot Framework conversation id, split: the conversation itself
    (`base`) and, for a channel thread, its root message (`root`)."""

    base: str
    root: str = ""

    @classmethod
    def parse(cls, value: Any, what: str = "conversation_id") -> Conversation:
        if not isinstance(value, str):
            raise TeamsError(f"`{what}` must be text.", reason="invalid")
        base, sep, rest = value.partition(";messageid=")
        root = rest if sep else ""
        if sep and not _MESSAGE.fullmatch(root):
            raise TeamsError(
                f"`{what}` names a thread with an invalid message id.", reason="invalid"
            )
        if not (_THREAD.fullmatch(base) or _PERSONAL.fullmatch(base)):
            raise TeamsError(
                f"`{what}` must be a conversation id like 19:abc@thread.tacv2 (a channel, "
                "optionally with ;messageid=<thread>), 19:abc@thread.v2 (a group chat) or "
                "a:1abc... (a direct message), as the message event or a read tool gave it.",
                reason="invalid",
            )
        if root and not _CHANNEL_THREAD.fullmatch(base):
            raise TeamsError(f"`{what}`: only a channel has threads.", reason="invalid")
        return cls(base, root)

    @property
    def kind(self) -> str:
        if _CHANNEL_THREAD.fullmatch(self.base):
            return "channel"
        if self.base.endswith("@thread.v2"):
            return "groupChat"
        return "personal"

    def thread(self, root: str) -> str:
        """The Connector id of a thread in this channel."""
        return f"{self.base};messageid={root}"

    def __str__(self) -> str:
        return self.thread(self.root) if self.root else self.base


def _size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    value, unit = (n / 1024, "KB") if n < 1024 * 1024 else (n / (1024 * 1024), "MB")
    return f"{value:.1f}".removesuffix(".0") + f" {unit}"


def escape(text: str) -> str:
    """`text` with `&`, `<` and `>` as entities: nothing in it is read as a
    mention (`<at>`) or markup."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def html_to_text(content: str) -> str:
    """A message body as plain text: line breaks kept, tags dropped,
    entities decoded."""
    text = _BREAK.sub("\n", content)
    text = _TAG.sub("", text)
    text = html.unescape(text).replace("\xa0", " ")
    lines = [" ".join(line.split()) for line in text.splitlines()]
    return "\n".join(lines).strip()


def split_message(text: str, limit: int = MESSAGE_MAX, *, first: int | None = None) -> list[str]:
    """`text` escaped (`escape`) and cut into messages of at most `limit`
    characters as sent -- the length counts the entities, so a text full
    of `<` or `&` still fits --, at a paragraph, a line or a space where one
    is near, never inside an entity. `first` is a smaller limit for the
    first part (room for mentions). Raises when it would take more than
    `MAX_PARTS`."""
    text = escape(text.strip())
    if not text:
        raise TeamsError("`text` is required.", reason="invalid")
    parts: list[str] = []
    while True:
        room = first if first is not None and not parts else limit
        if len(text) <= room:
            break
        window = text[:room]
        cut = -1
        for separator in ("\n\n", "\n", " "):
            cut = window.rfind(separator)
            if cut >= room // 2:
                break
            cut = -1
        if cut < 0:
            cut = room
            entity = window.rfind("&")
            if entity >= 0 and ";" not in window[entity:]:
                cut = entity  # never split &amp; and its kind
        parts.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
        if len(parts) > MAX_PARTS:
            break
    if text:
        parts.append(text)
    if len(parts) > MAX_PARTS:
        raise TeamsError(
            f"The text is too long: it would take more than {MAX_PARTS} messages. Shorten "
            "it, or upload it as a file.",
            reason="invalid",
        )
    return parts


def allowed_service_url(url: Any) -> bool:
    """https, the default port, on the Teams Connector host itself."""
    if not isinstance(url, str):
        return False
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme != "https" or port not in (None, 443) or parsed.username:
        return False
    host = (parsed.hostname or "").lower()
    return host in SERVICE_HOSTS


def _download_url(url: httpx.URL) -> bool:
    return (
        url.scheme == "https"
        and url.port in (None, 443)
        and any(url.host.endswith(s) for s in _DOWNLOAD_SUFFIXES)
    )


def _graph_url(url: httpx.URL) -> bool:
    return url.scheme == "https" and url.host == "graph.microsoft.com" and url.port in (None, 443)


# --- cards ------------------------------------------------------------------


def _https(value: Any) -> str:
    if not isinstance(value, str):
        raise TeamsError("A button's `url` must be text.", reason="invalid")
    try:
        parsed = urlsplit(value)
    except ValueError:
        parsed = None
    if parsed is None or parsed.scheme != "https" or not parsed.hostname or parsed.username:
        raise TeamsError(
            "A button's `url` must be an https address; buttons only open links.",
            reason="invalid",
        )
    return value


def build_card(card: Any) -> dict[str, Any]:
    """An Adaptive Card (1.4) from `{title, text, facts: [{title, value}],
    buttons: [{title, url}]}`. Buttons only open https links; nothing in the
    card can submit data back to the bot."""
    if not isinstance(card, dict):
        raise TeamsError("`card` must be an object with a title.", reason="invalid")
    unknown = sorted(set(card) - {"title", "text", "facts", "buttons"})
    if unknown:
        raise TeamsError(f"`card.{one_line(unknown[0], 40)}` is not supported.", reason="invalid")
    title = card.get("title")
    if not isinstance(title, str) or not title.strip():
        raise TeamsError("`card.title` is required.", reason="invalid")
    body: list[dict[str, Any]] = [
        {
            "type": "TextBlock",
            "text": one_line(title, 200),
            "weight": "Bolder",
            "size": "Medium",
            "wrap": True,
        }
    ]
    text = card.get("text")
    if text is not None:
        if not isinstance(text, str):
            raise TeamsError("`card.text` must be text.", reason="invalid")
        if len(text) > MESSAGE_MAX:
            raise TeamsError(f"`card.text` is at most {MESSAGE_MAX} characters.", reason="invalid")
        if text.strip():
            body.append({"type": "TextBlock", "text": text.strip(), "wrap": True})
    facts = card.get("facts") or []
    if not isinstance(facts, list) or len(facts) > MAX_FACTS:
        raise TeamsError(f"`card.facts` is a list of at most {MAX_FACTS}.", reason="invalid")
    shaped_facts = []
    for fact in facts:
        if not isinstance(fact, dict) or not isinstance(fact.get("title"), str):
            raise TeamsError("Each fact is `{title, value}`.", reason="invalid")
        shaped_facts.append(
            {"title": one_line(fact["title"], 100), "value": one_line(fact.get("value"), 500)}
        )
    if shaped_facts:
        body.append({"type": "FactSet", "facts": shaped_facts})
    buttons = card.get("buttons") or []
    if not isinstance(buttons, list) or len(buttons) > MAX_BUTTONS:
        raise TeamsError(f"`card.buttons` is a list of at most {MAX_BUTTONS}.", reason="invalid")
    actions = []
    for button in buttons:
        if not isinstance(button, dict) or not isinstance(button.get("title"), str):
            raise TeamsError("Each button is `{title, url}`.", reason="invalid")
        unknown = sorted(set(button) - {"title", "url"})
        if unknown:
            raise TeamsError("A button has only `title` and `url`.", reason="invalid")
        actions.append(
            {
                "type": "Action.OpenUrl",
                "title": one_line(button["title"], 80),
                "url": _https(button.get("url")),
            }
        )
    out: dict[str, Any] = {
        "type": "AdaptiveCard",
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "version": "1.4",
        "body": body,
    }
    if actions:
        out["actions"] = actions
    return out


# --- messages as the tools hand them on --------------------------------------


def shape_message(raw: Mapping[str, Any]) -> dict[str, Any]:
    """A Graph chatMessage, compact, its text cut."""
    sender = raw.get("from") or {}
    user = sender.get("user") or {}
    app = sender.get("application") or {}
    body = raw.get("body") or {}
    content = str(body.get("content") or "")
    text = html_to_text(content) if body.get("contentType") == "html" else content
    out: dict[str, Any] = {
        "id": str(raw.get("id") or ""),
        "author": {
            "id": str(user.get("id") or app.get("id") or ""),
            "name": one_line(user.get("displayName") or app.get("displayName") or "", 100),
            "bot": bool(app),
        },
        "created": str(raw.get("createdDateTime") or ""),
        "text": text[:MAX_TEXT_CHARS],
    }
    if raw.get("replyToId"):
        out["thread_id"] = str(raw["replyToId"])
    if len(text) > MAX_TEXT_CHARS:
        out["text_truncated"] = True
    if raw.get("lastEditedDateTime"):
        out["edited"] = True
    if raw.get("deletedDateTime"):
        out["deleted"] = True
    files = [_attachment(a) for a in raw.get("attachments") or [] if _is_file(a)]
    files += [
        {"id": f"hosted:{h}", "name": "image", "type": "image"}
        for h in dict.fromkeys(_HOSTED.findall(content))
    ]
    if files:
        out["attachments"] = files[:20]
    return out


def _is_file(raw: Mapping[str, Any]) -> bool:
    return raw.get("contentType") == "reference"


def _attachment(raw: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": one_line(raw.get("id"), 200),
        "name": one_line(raw.get("name") or "file", 200),
        "type": "file",
    }


def file_argument(value: Any) -> tuple[str, bytes, str]:
    """The file core put in place of a run-file id (`x-oc8-file`): its name,
    bytes and type."""
    if not isinstance(value, dict) or not value.get("content_base64"):
        raise TeamsError(
            "`file` must be the id of a file of this run (from a tool that returned one, "
            "or write_output_file).",
            reason="invalid",
        )
    try:
        data = base64.b64decode(str(value["content_base64"]), validate=True)
    except (binascii.Error, ValueError):
        raise TeamsError("The file could not be read.", reason="invalid") from None
    if not data:
        raise TeamsError("The file is empty.", reason="invalid")
    if len(data) > MAX_FILE_BYTES:
        raise TeamsError(
            f"The file is {_size(len(data))}; at most {_size(MAX_FILE_BYTES)} is uploaded.",
            reason="invalid",
        )
    name = safe_file_name(value.get("name"))
    return name, data, one_line(value.get("mime_type") or "application/octet-stream", 100)


def safe_file_name(value: Any) -> str:
    """A name SharePoint takes: none of its forbidden characters, no leading
    dot or trailing dot or space."""
    name = re.sub(r'[\\/:*?"<>|#%]', "_", one_line(value or "file", 200))
    return name.strip(" .") or "file"


# --- the client --------------------------------------------------------------


@dataclass
class _Token:
    value: str
    expires_at: float


@dataclass
class Client:
    """One bot registration's calls. Every failure is a `TeamsError`."""

    app_id: str
    app_password: str = field(repr=False)
    tenant_id: str
    service_url: str = DEFAULT_SERVICE_URL
    #: Activities this client posted, `(conversation base, activity id)`.
    posted: set[tuple[str, str]] = field(default_factory=set)
    _tokens: dict[str, _Token] = field(default_factory=dict, repr=False)
    _http: httpx.AsyncClient | None = field(default=None, repr=False)
    opened_on: Any = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self.app_id = self.app_id.strip()
        self.tenant_id = self.tenant_id.strip()
        if not self.app_id or not self.app_password:
            raise TeamsError(
                "No Teams bot is set. Choose a Teams bot login for this agent.", reason="auth"
            )
        if not _GUID.fullmatch(self.app_id):
            raise TeamsError("The Microsoft App ID must be a GUID.", reason="invalid")
        if not _GUID.fullmatch(self.tenant_id):
            # A domain (contoso.onmicrosoft.com) mints tokens too, but Teams
            # names the tenant by its GUID in every activity: with a domain
            # here, every message would be dropped as another tenant's.
            raise TeamsError(
                "The tenant id must be your Entra Directory (tenant) ID, a GUID like "
                "00000000-0000-0000-0000-000000000000, not a domain such as "
                "contoso.onmicrosoft.com. Find it in Entra ID -> Overview. The bot "
                "registration must be single-tenant.",
                reason="invalid",
            )
        if not allowed_service_url(self.service_url):
            raise TeamsError("That Bot Framework address is not Microsoft's.", reason="invalid")

    @property
    def bot_id(self) -> str:
        return f"28:{self.app_id}"

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Client:
        return cls(
            app_id=env.get(APP_ID_ENV, ""),
            app_password=env.get(APP_PASSWORD_ENV, ""),
            tenant_id=env.get(TENANT_ENV, ""),
        )

    @classmethod
    def from_fields(cls, fields: Mapping[str, str]) -> Client:
        return cls(
            app_id=str(fields.get("app_id") or ""),
            app_password=str(fields.get("app_password") or ""),
            tenant_id=str(fields.get("tenant_id") or ""),
        )

    def _client(self) -> httpx.AsyncClient:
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

    # --- HTTP -----------------------------------------------------------

    async def _send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """One request; 429s waited out within `MAX_RATE_LIMIT_WAIT`."""
        waited = 0.0
        while True:
            try:
                response = await self._client().request(method, url, **kwargs)
            except httpx.TimeoutException:
                raise TeamsError(
                    "Microsoft did not answer in time. Try again.", reason="unreachable"
                ) from None
            except httpx.HTTPError as exc:
                raise TeamsError(
                    f"Microsoft is not reachable ({type(exc).__name__}).", reason="unreachable"
                ) from None
            if response.status_code != 429:
                return response
            try:
                wait = max(float(response.headers.get("Retry-After", "1")), 0.05)
            except ValueError:
                wait = 1.0
            if waited + wait > MAX_RATE_LIMIT_WAIT:
                raise TeamsError(
                    f"Microsoft is rate limiting this bot; it asked to wait {wait:.0f} "
                    "seconds. Try again later.",
                    reason="unreachable",
                )
            waited += wait
            await sleep(wait)

    async def token(self, scope: str) -> str:
        """A client-credentials token for `scope`, from the bot's own tenant,
        cached until shortly before it expires."""
        held = self._tokens.get(scope)
        if held is not None and held.expires_at > clock():
            return held.value
        response = await self._send(
            "POST",
            TOKEN_URL.format(tenant=quote(self.tenant_id, safe="")),
            data={
                "grant_type": "client_credentials",
                "client_id": self.app_id,
                "client_secret": self.app_password,
                "scope": scope,
            },
        )
        if response.status_code in (400, 401, 403):
            raise TeamsError(
                "Microsoft refused the app id, client secret or tenant id. Check that the "
                "bot registration is single-tenant in this tenant, and copy a current client "
                "secret into the login.",
                reason="auth",
                status=response.status_code,
            )
        body = _json_body(response)
        value = body.get("access_token")
        if response.status_code != 200 or not isinstance(value, str) or not value:
            raise TeamsError(
                f"Microsoft's sign-in did not answer as expected (HTTP {response.status_code}).",
                status=response.status_code,
            )
        try:
            lifetime = int(body.get("expires_in") or 0)
        except (TypeError, ValueError):
            lifetime = 0
        self._tokens[scope] = _Token(value, clock() + max(lifetime - TOKEN_MARGIN_SECONDS, 0))
        return value

    async def bot(
        self, method: str, path: str, *, body: Any = None, missing: str = ""
    ) -> dict[str, Any]:
        """One Connector call under the service URL; `path` already quoted."""
        if not allowed_service_url(self.service_url):
            raise TeamsError("That Bot Framework address is not Microsoft's.", reason="invalid")
        token = await self.token(BOT_SCOPE)
        url = self.service_url.rstrip("/") + path
        response = await self._send(
            method, url, json=body, headers={"Authorization": f"Bearer {token}"}
        )
        if response.status_code < 300:
            return _json_body(response) if response.content else {}
        raise _refusal("bot", response, missing)

    async def graph(self, method: str, path: str, *, body: Any = None, missing: str = "") -> Any:
        """One Graph call; `path` already quoted."""
        token = await self.token(GRAPH_SCOPE)
        response = await self._send(
            method, GRAPH + path, json=body, headers={"Authorization": f"Bearer {token}"}
        )
        if response.status_code < 300:
            return _json_body(response) if response.content else {}
        raise _refusal("graph", response, missing)

    # --- reading --------------------------------------------------------

    async def team(self, value: str) -> dict[str, Any]:
        """A team's thread id, name and Microsoft 365 group id, by its thread
        id (Connector)."""
        raw = await self.bot(
            "GET",
            f"/v3/teams/{_q(value)}",
            missing="The bot is not in that team: add the Teams app to it.",
        )
        return {
            "id": one_line(raw.get("id") or value, 300),
            "name": one_line(raw.get("name"), 200),
            "group_id": one_line(raw.get("aadGroupId"), 60),
        }

    async def group_id(self, value: str) -> str:
        """The Microsoft 365 group id Graph names a team by."""
        if _GUID.fullmatch(value):
            return value
        found = str((await self.team(value))["group_id"])
        if not _GUID.fullmatch(found):
            raise TeamsError("Teams did not name that team's group id.", reason="invalid")
        return found

    async def channels(self, team: str) -> list[dict[str, Any]]:
        """The channels of a team the bot is in (Graph, RSC
        ChannelSettings.Read.Group)."""
        group = await self.group_id(team)
        raw = await self.graph(
            "GET",
            f"/teams/{_q(group)}/channels?$select=id,displayName,membershipType",
            missing="That team is not there, or the Teams app is not installed in it.",
        )
        return [
            {
                "id": one_line(c.get("id"), 300),
                "name": one_line(c.get("displayName"), 200),
                "membership": one_line(c.get("membershipType"), 30),
            }
            for c in (raw.get("value") or [])[:200]
        ]

    async def channel_messages(self, team: str, channel: str, top: int) -> list[dict[str, Any]]:
        group = await self.group_id(team)
        raw = await self.graph(
            "GET",
            f"/teams/{_q(group)}/channels/{_q(channel)}/messages?$top={top}",
            missing="That channel is not there, or the Teams app is not installed in its team.",
        )
        return [shape_message(m) for m in raw.get("value") or []]

    async def thread(
        self, team: str, channel: str, root: str, top: int
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        group = await self.group_id(team)
        base = f"/teams/{_q(group)}/channels/{_q(channel)}/messages/{_q(root)}"
        missing = "That message is not there, or the Teams app is not installed in its team."
        first = await self.graph("GET", base, missing=missing)
        replies = await self.graph("GET", f"{base}/replies?$top={top}", missing=missing)
        ordered = sorted(replies.get("value") or [], key=lambda r: str(r.get("createdDateTime")))
        return shape_message(first), [shape_message(r) for r in ordered]

    async def chat_messages(self, chat: str, top: int) -> list[dict[str, Any]]:
        raw = await self.graph(
            "GET",
            f"/chats/{_q(chat)}/messages?$top={top}",
            missing="That chat is not there, or the Teams app is not installed in it.",
        )
        return [shape_message(m) for m in raw.get("value") or []]

    async def _message_path(
        self, message: str, *, team: str, channel: str, chat: str, thread: str
    ) -> str:
        if chat:
            return f"/chats/{_q(chat)}/messages/{_q(message)}"
        if team and channel:
            group = await self.group_id(team)
            base = f"/teams/{_q(group)}/channels/{_q(channel)}/messages"
            if thread and thread != message:
                return f"{base}/{_q(thread)}/replies/{_q(message)}"
            return f"{base}/{_q(message)}"
        raise TeamsError(
            "Name where the message is: `chat_id`, or `team_id` and `channel_id` (and "
            "`thread_id` for a reply in a thread).",
            reason="invalid",
        )

    async def message(
        self, message: str, *, team: str = "", channel: str = "", chat: str = "", thread: str = ""
    ) -> dict[str, Any]:
        path = await self._message_path(
            message, team=team, channel=channel, chat=chat, thread=thread
        )
        raw: dict[str, Any] = await self.graph(
            "GET", path, missing="That message is not there, or the bot cannot read it."
        )
        return raw

    async def member(self, conversation: Conversation, user: str) -> dict[str, Any]:
        raw = await self.bot(
            "GET",
            f"/v3/conversations/{_q(conversation.base)}/members/{_q(user)}",
            missing="That user is not a member of the conversation.",
        )
        return {
            "id": one_line(raw.get("id"), 300),
            "object_id": one_line(raw.get("aadObjectId"), 60),
            "name": one_line(raw.get("name"), 200),
            "email": one_line(raw.get("email") or raw.get("userPrincipalName"), 200),
            "role": one_line(raw.get("userRole"), 30),
        }

    async def attachment(
        self, message: str, file: str, **where: str
    ) -> tuple[dict[str, Any], bytes]:
        """A file of a message: a SharePoint or OneDrive file it links, or an
        image held in the message itself (`hosted:<id>`, RSC).

        A linked file is fetched only from where the conversation keeps its
        files: in a channel, the channel's files folder and below it; in a
        chat, the "Microsoft Teams Chat Files" folder of the OneDrive of the
        person who sent the message. A message can link any address, and
        the app's Graph token (Files.Read.All) could read almost any file of
        the organisation: without this check anyone who can write to the bot
        could have it fetch files they may not see. The item is looked up,
        its drive compared and its ancestors walked up to that folder (by
        item id), and only then its content read -- by drive and item id,
        never by the link again.

        Left over: a file inside that folder whose permissions were broken
        off (shared with fewer people than the channel or chat) is still
        read, because the app sees past item permissions."""
        path = await self._message_path(message, **where)
        if file.startswith("hosted:"):
            hosted = file.removeprefix("hosted:")
            data = await self._download(
                httpx.URL(GRAPH + f"{path}/hostedContents/{_q(hosted)}/$value"), graph=True
            )
            return {"id": file, "name": "image", "type": "image", "size": len(data)}, data
        raw = await self.graph(
            "GET", path, missing="That message is not there, or the bot cannot read it."
        )
        found = next(
            (a for a in raw.get("attachments") or [] if str(a.get("id") or "") == file), None
        )
        if found is None or not _is_file(found):
            raise TeamsError("That message has no file with this id.", reason="invalid")
        link = str(found.get("contentUrl") or "")
        if not link or not _download_url(httpx.URL(link)):
            raise TeamsError("That file is not stored in SharePoint, so it is not fetched.")
        share = "u!" + base64.urlsafe_b64encode(link.encode()).decode().rstrip("=")
        item = await self.graph(
            "GET",
            f"/shares/{share}/driveItem?$select=id,name,size,file,parentReference",
            missing="The file is gone, or the app may not read it (it needs the Graph "
            "application permission Files.Read.All or Files.ReadWrite.All).",
        )
        drive = str((item.get("parentReference") or {}).get("driveId") or "")
        item_id = str(item.get("id") or "")
        home_drive, home_folder = await self._files_home(raw, **where)
        inside = (
            bool(drive and item_id)
            and drive == home_drive
            and bool(home_folder)
            and await self._inside(drive, item, home_folder)
        )
        if not inside:
            raise TeamsError(
                "That file is not stored with this conversation's files (the channel's files "
                "folder, or the chat files of the person who sent it), so it is not fetched.",
                reason="invalid",
            )
        size = int(item.get("size") or 0)
        if size > MAX_FILE_BYTES:
            raise TeamsError(
                f"The file is {_size(size)}; at most {_size(MAX_FILE_BYTES)} is fetched.",
                reason="invalid",
            )
        details = {
            "id": file,
            "name": safe_file_name(item.get("name") or found.get("name")),
            "type": one_line(
                (item.get("file") or {}).get("mimeType") or "application/octet-stream", 100
            ),
            "size": size,
        }
        data = await self._download(
            httpx.URL(GRAPH + f"/drives/{_q(drive)}/items/{_q(item_id)}/content"), graph=True
        )
        details["size"] = len(data)
        return details, data

    async def _files_home(
        self,
        message: Mapping[str, Any],
        *,
        chat: str = "",
        team: str = "",
        channel: str = "",
        thread: str = "",
    ) -> tuple[str, str]:
        """`(drive id, folder item id)` where the conversation's files live:
        a channel's files folder (Graph `filesFolder`, RSC File.Read.Group);
        for a chat, the sender's OneDrive folder Teams puts chat files in,
        found by its English or German path; with neither (another
        locale) the file is refused."""
        if chat:
            sender = str(((message.get("from") or {}).get("user") or {}).get("id") or "")
            if not _GUID.fullmatch(sender):
                raise TeamsError(
                    "Only a file a person sent in the chat is fetched.", reason="invalid"
                )
            for name in CHAT_FILES_FOLDERS:
                try:
                    folder = await self.graph(
                        "GET",
                        f"/users/{_q(sender)}/drive/root:/{_q(name)}?$select=id,parentReference",
                    )
                except TeamsError as exc:
                    if exc.status == 404:
                        continue
                    raise
                return _home(folder)
            # Another locale's folder name: refuse rather than widen to the
            # sender's whole OneDrive.
            raise TeamsError(
                "That file is not in the sender's Teams chat files folder (the folder could "
                "not be found under its English or German name), so it is not fetched.",
                reason="invalid",
            )
        group = await self.group_id(team)
        folder = await self.graph(
            "GET",
            f"/teams/{_q(group)}/channels/{_q(channel)}/filesFolder",
            missing="That channel has no files folder the app may see.",
        )
        return _home(folder)

    async def _inside(self, drive: str, item: Mapping[str, Any], folder: str) -> bool:
        """Whether `item` sits in `folder` or below it, walking its parents
        by id (at most `MAX_FOLDER_DEPTH` levels)."""
        parent = str((item.get("parentReference") or {}).get("id") or "")
        for _level in range(MAX_FOLDER_DEPTH):
            if not parent:
                return False
            if parent == folder:
                return True
            up = await self.graph(
                "GET", f"/drives/{_q(drive)}/items/{_q(parent)}?$select=id,parentReference"
            )
            parent = str((up.get("parentReference") or {}).get("id") or "")
        return False

    async def _download(self, url: httpx.URL, *, graph: bool) -> bytes:
        """Bytes, read in pieces and cut off at `MAX_FILE_BYTES`. The Graph
        token goes to graph.microsoft.com only; a redirect is followed by
        hand, at most twice, and only to a SharePoint host, without it."""
        token = await self.token(GRAPH_SCOPE) if graph else ""
        for _hop in range(3):
            if _graph_url(url):
                headers = {"Authorization": f"Bearer {token}"}
            elif _download_url(url):
                headers = {}
            else:
                raise TeamsError("That file is not stored in SharePoint, so it is not fetched.")
            data = bytearray()
            try:
                async with self._client().stream("GET", url, headers=headers) as response:
                    if response.status_code in (301, 302, 303, 307, 308):
                        url = url.join(response.headers.get("location", ""))
                        continue
                    if response.status_code != 200:
                        raise TeamsError(
                            "The file could not be fetched (HTTP "
                            f"{response.status_code}). Reading files needs the Graph "
                            "application permission Files.Read.All or Files.ReadWrite.All.",
                            reason="invalid",
                            status=response.status_code,
                        )
                    async for chunk in response.aiter_bytes():
                        data.extend(chunk)
                        if len(data) > MAX_FILE_BYTES:
                            raise TeamsError(
                                f"The file is larger than {_size(MAX_FILE_BYTES)}.",
                                reason="invalid",
                            )
            except httpx.HTTPError as exc:
                raise TeamsError(
                    f"The file could not be fetched ({type(exc).__name__}).",
                    reason="unreachable",
                ) from None
            return bytes(data)
        raise TeamsError("The file could not be fetched (too many redirects).", reason="invalid")

    # --- writing --------------------------------------------------------

    def _activity(self, text: str = "", **extra: Any) -> dict[str, Any]:
        activity: dict[str, Any] = {"type": "message", "from": {"id": self.bot_id}}
        if text:
            activity["text"] = text
            activity["textFormat"] = "markdown"
        activity.update(extra)
        return activity

    async def _post(self, conversation: str, activity: dict[str, Any], reply_to: str = "") -> str:
        path = f"/v3/conversations/{_q(conversation)}/activities"
        if reply_to:
            path += f"/{_q(reply_to)}"
            activity = {**activity, "replyToId": reply_to}
        raw = await self.bot(
            "POST",
            path,
            body=activity,
            missing="That conversation is not there, or the bot is not in it: add the "
            "Teams app to the team or chat.",
        )
        posted = str(raw.get("id") or "")
        if posted:
            self.posted.add((Conversation.parse(conversation).base, posted))
        return posted

    async def mentions(
        self, conversation: Conversation, users: Sequence[str]
    ) -> tuple[str, list[dict[str, Any]]]:
        """`<at>` text and the mention entities for `users`, each looked up
        as a member of the conversation (the name is the member's own)."""
        if len(users) > MAX_MENTIONS:
            raise TeamsError(f"At most {MAX_MENTIONS} people are mentioned.", reason="invalid")
        texts: list[str] = []
        entities: list[dict[str, Any]] = []
        for user in dict.fromkeys(users):
            found = await self.member(conversation, user_id(user, "mention_user_ids"))
            name = escape(found["name"] or "someone")
            tag = f"<at>{name}</at>"
            texts.append(tag)
            entities.append(
                {
                    "type": "mention",
                    "text": tag,
                    "mentioned": {"id": found["id"] or user, "name": name},
                }
            )
        return " ".join(texts), entities

    async def _reply_target(
        self, conversation: Conversation, message: str, *, team: str
    ) -> tuple[str, str]:
        """`(Connector conversation id, activity id)` to answer, after making
        sure the message is there -- so a reply is never a general send:

        * a channel: read back through Graph (needs `team_id`), the thread's
          first post and, for a reply in it, the reply itself;
        * a group chat: read back through Graph;
        * a direct message: `message` must be the reply key the event handed
          the agent (`reply_ref`); Graph cannot read a personal chat."""
        if conversation.kind == "personal":
            return conversation.base, check_reply_ref(
                self.app_password, self.app_id, conversation.base, message, clock()
            )
        message = message_id(message)
        gone = "That message is not there, so nothing was posted."
        if conversation.kind == "groupChat":
            await self.graph(
                "GET", f"/chats/{_q(conversation.base)}/messages/{_q(message)}", missing=gone
            )
            return conversation.base, message
        if not team:
            raise TeamsError(
                "`team_id` is required to answer in a channel (the message event names it).",
                reason="invalid",
            )
        root = conversation.root or message
        group = await self.group_id(team)
        base = f"/teams/{_q(group)}/channels/{_q(conversation.base)}/messages/{_q(root)}"
        await self.graph("GET", base, missing=gone)
        if message != root:
            await self.graph("GET", f"{base}/replies/{_q(message)}", missing=gone)
        return conversation.thread(root), message

    async def reply(
        self,
        conversation: Conversation,
        message: str,
        text: str,
        *,
        team: str = "",
        mention: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Answer `message` where it was written: in a channel, in its thread
        (the conversation's own thread, else the message starts one); in a
        chat, in the chat -- only once the message is known to be there
        (`_reply_target`). A long text is split; mentions go in the first
        part. The text is escaped, so it mentions only whom `mention` names."""
        target, message = await self._reply_target(conversation, message, team=team)
        prefix, entities = await self.mentions(conversation, mention) if mention else ("", [])
        parts = split_message(text, first=MESSAGE_MAX - len(prefix) - 1 if prefix else None)
        ids: list[str] = []
        for n, part in enumerate(parts):
            extra: dict[str, Any] = {}
            if n == 0 and entities:
                part = f"{prefix} {part}"
                extra["entities"] = entities
            ids.append(await self._post(target, self._activity(part, **extra), reply_to=message))
        return {"conversation_id": target, "message_ids": ids, "messages": len(ids)}

    async def new_post(self, channel: str, activity: dict[str, Any]) -> tuple[str, str]:
        """A new channel post: `(thread conversation id, activity id)`."""
        raw = await self.bot(
            "POST",
            "/v3/conversations",
            body={
                "isGroup": True,
                "bot": {"id": self.bot_id},
                "tenantId": self.tenant_id,
                "channelData": {"channel": {"id": channel}, "tenant": {"id": self.tenant_id}},
                "activity": activity,
            },
            missing="That channel is not there, or the Teams app is not installed in its team.",
        )
        posted = str(raw.get("activityId") or "")
        thread = str(raw.get("id") or "")
        if not posted and thread:
            posted = Conversation.parse(thread).root
        if posted:
            self.posted.add((channel, posted))
        return thread or f"{channel};messageid={posted}", posted

    async def send_message(self, channel: str, text: str) -> dict[str, Any]:
        """A new post in a channel; the rest of a long text as replies in its
        thread."""
        parts = split_message(text)
        thread, first = await self.new_post(channel, self._activity(parts[0]))
        ids = [first]
        for part in parts[1:]:
            ids.append(await self._post(thread, self._activity(part), reply_to=first))
        return {"conversation_id": thread, "message_ids": ids, "messages": len(ids)}

    async def direct_conversation(self, user: str) -> str:
        """The 1:1 conversation with `user`; Teams gives one only when the
        person has the app installed."""
        try:
            raw = await self.bot(
                "POST",
                "/v3/conversations",
                body={
                    "isGroup": False,
                    "bot": {"id": self.bot_id},
                    "members": [{"id": user}],
                    "tenantId": self.tenant_id,
                    "channelData": {"tenant": {"id": self.tenant_id}},
                },
            )
        except TeamsError as exc:
            if exc.status in (400, 403, 404):
                raise TeamsError(
                    "Teams would not open a direct message with this person. A bot can "
                    "write first only to someone who has its Teams app installed. Fix: "
                    "install the app for the person (Apps -> the app -> Add), or have an "
                    "administrator pre-install it with a Teams app setup policy.",
                    reason="invalid",
                    status=exc.status,
                ) from None
            raise
        conversation = str(raw.get("id") or "")
        if not conversation:
            raise TeamsError("Teams did not name the direct-message conversation.")
        return conversation

    async def send_direct(self, user: str, text: str) -> dict[str, Any]:
        parts = split_message(text)
        conversation = await self.direct_conversation(user)
        ids = [await self._post(conversation, self._activity(p)) for p in parts]
        return {"conversation_id": conversation, "message_ids": ids, "messages": len(ids)}

    def _card_activity(self, card: dict[str, Any]) -> dict[str, Any]:
        return self._activity(
            attachments=[
                {"contentType": "application/vnd.microsoft.card.adaptive", "content": card}
            ]
        )

    async def send_card(self, conversation: Conversation, card: dict[str, Any]) -> dict[str, Any]:
        """A card as a new message: a new post in a channel (or in the
        thread the conversation names), else into the chat."""
        activity = self._card_activity(card)
        if conversation.kind == "channel" and not conversation.root:
            thread, posted = await self.new_post(conversation.base, activity)
            return {"conversation_id": thread, "message_id": posted}
        posted = await self._post(
            str(conversation), activity, reply_to=conversation.root if conversation.root else ""
        )
        return {"conversation_id": str(conversation), "message_id": posted}

    async def reply_card(
        self, conversation: Conversation, message: str, card: dict[str, Any], *, team: str = ""
    ) -> dict[str, Any]:
        """A card as the answer to `message`, always: in a channel into its
        thread, in a chat as a reply in the chat. Never a new post, and only
        to a message that is there (`_reply_target`)."""
        target, message = await self._reply_target(conversation, message, team=team)
        posted = await self._post(target, self._card_activity(card), reply_to=message)
        return {"conversation_id": target, "message_id": posted}

    async def _own(
        self, conversation: Conversation, message: str, verb: str, team: str = ""
    ) -> None:
        """Refuse unless the bot itself wrote `message`: one this bridge
        process posted (it lives as long as the agent's tool session, so
        usually one run), or one Graph names as the app's. Graph can check
        a group chat, and a channel when `team` is given; a direct message
        it cannot read, so there only what this bridge process posted can be
        edited or deleted -- best effort, a message from an earlier run is
        refused."""
        if (conversation.base, message) in self.posted:
            return
        author = ""
        if conversation.kind == "groupChat":
            raw = await self.message(message, chat=conversation.base)
            author = str(((raw.get("from") or {}).get("application") or {}).get("id") or "")
        elif conversation.kind == "channel" and team:
            raw = await self.message(
                message, team=team, channel=conversation.base, thread=conversation.root
            )
            author = str(((raw.get("from") or {}).get("application") or {}).get("id") or "")
        elif conversation.kind == "channel":
            raise TeamsError(
                f"To check that the bot wrote this message before it is {verb}, give "
                "`team_id` too.",
                reason="invalid",
            )
        if author.lower() != self.app_id.lower():
            raise TeamsError(
                f"Only the bot's own messages can be {verb}; this one was written by "
                "somebody else, or the bot cannot tell.",
                reason="invalid",
            )

    async def edit(
        self, conversation: Conversation, message: str, text: str, *, team: str = ""
    ) -> dict[str, Any]:
        text = escape(text.strip())
        if not text or len(text) > MESSAGE_MAX:
            raise TeamsError(
                f"`text` must be 1 to {MESSAGE_MAX} characters (counting & < > as several) "
                "to edit a message.",
                reason="invalid",
            )
        await self._own(conversation, message, "edited", team)
        await self.bot(
            "PUT",
            f"/v3/conversations/{_q(str(conversation))}/activities/{_q(message)}",
            body=self._activity(text, id=message),
            missing="That message is not there.",
        )
        return {"conversation_id": str(conversation), "message_id": message, "edited": True}

    async def delete(
        self, conversation: Conversation, message: str, *, team: str = ""
    ) -> dict[str, Any]:
        await self._own(conversation, message, "deleted", team)
        await self.bot(
            "DELETE",
            f"/v3/conversations/{_q(str(conversation))}/activities/{_q(message)}",
            missing="That message is not there.",
        )
        self.posted.discard((conversation.base, message))
        return {"conversation_id": str(conversation), "message_id": message, "deleted": True}

    async def upload(
        self,
        conversation: Conversation,
        file: tuple[str, bytes, str],
        *,
        team: str,
        message: str = "",
    ) -> dict[str, Any]:
        """A file into the channel's own SharePoint folder (Graph), then a
        post with its link in the channel (or the thread). Only channels: a
        chat's file goes through a consent card the person must accept,
        which this bridge cannot see answered."""
        if conversation.kind != "channel":
            raise TeamsError(
                "Files can be shared in a channel only. In a chat or a direct message, Teams "
                "asks the person to accept each file first, which this bot cannot wait for: "
                "upload the file to a channel, or share a link to it instead.",
                reason="invalid",
            )
        if not team:
            raise TeamsError(
                "`team_id` is required to share a file in a channel.", reason="invalid"
            )
        if message and len(escape(message)) > MESSAGE_MAX // 2:
            raise TeamsError(
                f"The message with a file is at most {MESSAGE_MAX // 2} characters.",
                reason="invalid",
            )
        name, data, _mime = file
        group = await self.group_id(team)
        folder = await self.graph(
            "GET",
            f"/teams/{_q(group)}/channels/{_q(conversation.base)}/filesFolder",
            missing="That channel has no files folder the app may see.",
        )
        drive = str((folder.get("parentReference") or {}).get("driveId") or "")
        folder_id = str(folder.get("id") or "")
        if not drive or not folder_id:
            raise TeamsError("Teams did not name the channel's files folder.")
        item_path = f"/drives/{_q(drive)}/items/{_q(folder_id)}:/{_q(name)}:"
        no_write = (
            "The app may not write to the channel's files. It needs the Graph application "
            "permission Files.ReadWrite.All (or Sites.Selected with write access to the "
            "team's site), granted by an administrator."
        )
        if len(data) <= SIMPLE_UPLOAD_BYTES:
            item = await self._graph_put(
                f"{item_path}/content?@microsoft.graph.conflictBehavior=rename", data, no_write
            )
        else:
            session = await self.graph(
                "POST",
                f"{item_path}/createUploadSession",
                body={"item": {"@microsoft.graph.conflictBehavior": "rename"}},
                missing=no_write,
            )
            item = await self._session_put(str(session.get("uploadUrl") or ""), data)
        link = str(item.get("webUrl") or "")
        shown = safe_file_name(item.get("name") or name)
        if not link.startswith("https://"):
            raise TeamsError("Teams did not name a link to the uploaded file.")
        label = shown.replace("[", "(").replace("]", ")")
        text = (escape(message.strip()) + "\n\n" if message.strip() else "") + f"[{label}]({link})"
        if conversation.root:
            posted = await self._post(
                str(conversation), self._activity(text), reply_to=conversation.root
            )
            thread = str(conversation)
        else:
            thread, posted = await self.new_post(conversation.base, self._activity(text))
        return {
            "conversation_id": thread,
            "message_id": posted,
            "file": {"name": shown, "url": link, "size": len(data)},
        }

    async def _graph_put(self, path: str, data: bytes, refused: str) -> dict[str, Any]:
        token = await self.token(GRAPH_SCOPE)
        response = await self._send(
            "PUT",
            GRAPH + path,
            content=data,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/octet-stream",
            },
        )
        if response.status_code < 300:
            return _json_body(response)
        raise _refusal("graph", response, refused, forbidden=refused)

    async def _session_put(self, upload_url: str, data: bytes) -> dict[str, Any]:
        """The whole file in one range to Graph's pre-authenticated upload
        URL (a SharePoint host), without any token."""
        url = httpx.URL(upload_url)
        if not _download_url(url):
            raise TeamsError("Microsoft named an upload address that is not SharePoint's.")
        response = await self._send(
            "PUT",
            str(url),
            content=data,
            headers={"Content-Range": f"bytes 0-{len(data) - 1}/{len(data)}"},
        )
        if response.status_code not in (200, 201):
            raise TeamsError(f"SharePoint did not take the file (HTTP {response.status_code}).")
        return _json_body(response)


def _home(folder: Mapping[str, Any]) -> tuple[str, str]:
    drive = str((folder.get("parentReference") or {}).get("driveId") or "")
    item = str(folder.get("id") or "")
    if not drive or not item:
        raise TeamsError("Microsoft did not name the conversation's files folder.")
    return drive, item


def _q(value: str) -> str:
    return quote(value, safe="")


def _json_body(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise TeamsError(f"Microsoft did not answer as expected (HTTP {response.status_code}).")
    return body


def _refusal(
    side: str, response: httpx.Response, missing: str, *, forbidden: str = ""
) -> TeamsError:
    """Our own wording for a refused call; Microsoft's text stays out (it
    may quote what was sent)."""
    status = response.status_code
    try:
        code = one_line(((response.json() or {}).get("error") or {}).get("code"), 60)
    except (ValueError, AttributeError):
        code = ""
    if status == 401:
        return TeamsError(
            "Microsoft refused the bot's token. Check the login's client secret and tenant.",
            reason="auth",
            status=status,
        )
    if status == 403:
        if forbidden:
            return TeamsError(forbidden, reason="invalid", status=status)
        if side == "graph":
            return TeamsError(
                "Microsoft Graph refused the read. The Teams app must be installed in that "
                "team or chat (it grants the bot its read permissions there); reading files "
                "needs an application permission an administrator grants (Sites.Selected "
                "or Files.Read.All)." + (f" ({code})" if code else ""),
                reason="invalid",
                status=status,
            )
        return TeamsError(
            "Teams refused: the bot is not in that conversation, or may not post there. "
            "Add the Teams app to the team or chat." + (f" ({code})" if code else ""),
            reason="invalid",
            status=status,
        )
    if status == 404:
        return TeamsError(missing or "Not found.", reason="invalid", status=status)
    if status >= 500:
        return TeamsError(
            f"Microsoft has a problem (HTTP {status}). Try again later.", status=status
        )
    return TeamsError(
        f"Microsoft refused the call (HTTP {status}" + (f", {code}" if code else "") + ").",
        reason="invalid",
        status=status,
    )


async def check_login(client: Client) -> str:
    """Both tokens can be minted: the registration, the secret and the
    tenant fit. Sends nothing to anyone."""
    await client.token(BOT_SCOPE)
    await client.token(GRAPH_SCOPE)
    return client.app_id


# --- the "new message" event ----------------------------------------------------


def _from_bot(sender: Mapping[str, Any]) -> bool:
    return str(sender.get("id") or "").startswith("28:") or sender.get("role") == "bot"


def _channel_data(activity: Mapping[str, Any]) -> dict[str, Any]:
    data = activity.get("channelData")
    return data if isinstance(data, dict) else {}


def activity_tenant(activity: Mapping[str, Any]) -> str:
    tenant = (_channel_data(activity).get("tenant") or {}).get("id")
    if not tenant:
        tenant = (activity.get("conversation") or {}).get("tenantId")
    return str(tenant or "")


def references(activity: Mapping[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """What a verified activity tells about where the bot is: `(references
    to keep, keys to forget)`. A reference names a conversation the bot can
    post to (channel, group chat or team), with its service URL and
    tenant; ids and names only, never what a message says."""
    conversation = activity.get("conversation") or {}
    data = _channel_data(activity)
    team = data.get("team") or {}
    channel = data.get("channel") or {}
    service_url = str(activity.get("serviceUrl") or "")
    tenant = activity_tenant(activity)
    raw_id = str(conversation.get("id") or "")
    base = raw_id.partition(";messageid=")[0]
    kind = str(conversation.get("conversationType") or "")
    keep: list[dict[str, Any]] = []
    forget: list[str] = []
    common = {"service_url": service_url, "tenant_id": tenant}
    event = str(data.get("eventType") or "")
    action = str(activity.get("action") or "")
    if team.get("id"):
        team_ref = {
            "kind": "team",
            "id": one_line(team.get("id"), 300),
            "name": one_line(team.get("name"), 200),
            "group_id": one_line(team.get("aadGroupId"), 60),
            **common,
        }
        removed = event == "teamDeleted" or (
            activity.get("type") == "installationUpdate" and action.startswith("remove")
        )
        if removed:
            forget.append(f"team:{team_ref['id']}")
        else:
            keep.append(team_ref)
            if channel.get("id") and _CHANNEL_THREAD.fullmatch(str(channel.get("id"))):
                ref = {
                    "kind": "channel",
                    "id": one_line(channel.get("id"), 300),
                    "name": one_line(channel.get("name"), 200),
                    "team_id": team_ref["id"],
                    "team_name": team_ref["name"],
                    **common,
                }
                if event == "channelDeleted":
                    forget.append(f"channel:{ref['id']}")
                else:
                    keep.append(ref)
        return keep, forget
    if kind == "groupChat" and _CHAT_THREAD.fullmatch(base):
        key = f"chat:{base}"
        if activity.get("type") == "installationUpdate" and action.startswith("remove"):
            forget.append(key)
        else:
            keep.append(
                {
                    "kind": "chat",
                    "id": base,
                    "name": one_line(conversation.get("name"), 200),
                    **common,
                }
            )
    # A 1:1 conversation is not kept: it names a person, and nothing reads it
    # (the bridge opens a direct message itself, by user id).
    return keep, forget


def reference_key(ref: Mapping[str, Any]) -> str:
    return f"{ref.get('kind')}:{ref.get('id')}"


def _strip_mention(text: str, activity: Mapping[str, Any], bot: str) -> tuple[str, bool]:
    """The text without the bot's own `<at>` mention, and whether it was
    mentioned."""
    mentioned = False
    for entity in activity.get("entities") or []:
        if not isinstance(entity, dict) or entity.get("type") != "mention":
            continue
        who = str((entity.get("mentioned") or {}).get("id") or "")
        if who.lower() != bot.lower():
            continue
        mentioned = True
        tag = str(entity.get("text") or "")
        if tag:
            text = text.replace(tag, " ")
    return text, mentioned


def message_event(
    activity: Mapping[str, Any],
    app_id: str,
    tenant: str,
    *,
    secret: str = "",
    now: float | None = None,
) -> dict[str, Any] | None:
    """The `teams.message_received` payload of a verified activity, or None
    when it is not a new message for the agent: another kind of activity, an
    edit, the bot's own message or another bot's, another tenant's, or one
    with neither text nor files.

    In a direct message, `message_id` is a reply key (`reply_ref`, signed
    with the login's `secret`): the only message id the bridge lets the
    agent answer there. `activity_id` is the plain id in every case."""
    if activity.get("type") != "message":
        return None
    bot = f"28:{app_id}"
    sender = activity.get("from") or {}
    recipient = activity.get("recipient") or {}
    if str(recipient.get("id") or "").lower() not in ("", bot.lower()):
        return None
    if str(sender.get("id") or "").lower() == bot.lower() or _from_bot(sender):
        return None
    if tenant and activity_tenant(activity).lower() != tenant.lower():
        return None
    conversation = activity.get("conversation") or {}
    raw_id = str(conversation.get("id") or "")
    message = str(activity.get("id") or "")
    if not raw_id or not _MESSAGE.fullmatch(message):
        return None
    kind = str(conversation.get("conversationType") or "")
    if kind not in ("channel", "groupChat", "personal"):
        return None
    base, _sep, root = raw_id.partition(";messageid=")
    data = _channel_data(activity)
    raw_text = str(activity.get("text") or "")
    raw_text, mentions_bot = _strip_mention(raw_text, activity, bot)
    text = html_to_text(raw_text)
    files = [
        {
            "name": one_line(a.get("name") or "file", 200),
            "type": one_line(a.get("contentType"), 100),
        }
        for a in activity.get("attachments") or []
        if isinstance(a, dict) and a.get("contentType") not in ("text/html",)
    ][:10]
    if not text and not files:
        return None
    payload: dict[str, Any] = {
        "message_id": (
            reply_ref(secret, app_id, base, message, clock() if now is None else now)
            if kind == "personal"
            else message
        ),
        "activity_id": message,
        "conversation_id": raw_id if kind == "channel" else base,
        "conversation_type": kind,
        "is_dm": kind == "personal",
        "author_id": one_line(sender.get("id"), 300),
        "author_object_id": one_line(sender.get("aadObjectId"), 60),
        "author_name": one_line(sender.get("name"), 100),
        "mentions_bot": mentions_bot or kind == "personal",
        "text": text[:MAX_TEXT_CHARS],
        "tenant_id": activity_tenant(activity),
    }
    if len(text) > MAX_TEXT_CHARS:
        payload["text_truncated"] = True
    if kind == "channel":
        team = data.get("team") or {}
        channel = data.get("channel") or {}
        payload.update(
            channel_id=one_line(channel.get("id") or base, 300),
            channel_name=one_line(channel.get("name"), 100),
            team_id=one_line(team.get("aadGroupId") or team.get("id"), 300),
            team_name=one_line(team.get("name"), 100),
            thread_id=one_line(root or message, 30),
        )
        if root and root != message:
            payload["in_thread"] = True
    elif kind == "groupChat":
        payload.update(chat_id=base, chat_name=one_line(conversation.get("name"), 100))
    if files:
        payload["attachments"] = files
    return payload


def _listed(value: Any) -> list[str]:
    return [str(i) for i in value] if isinstance(value, list) else str(value or "").split(",")


def _conversations(value: Any) -> list[str]:
    return list(dict.fromkeys(i for i in _listed(value) if _THREAD.fullmatch(i)))


def _people(value: Any) -> list[str]:
    return list(
        dict.fromkeys(i.lower() for i in _listed(value) if _USER.fullmatch(i) or _GUID.fullmatch(i))
    )


def _on(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip():
        return value.strip().lower() != "false"
    return default


def merge(configs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Several triggers' settings as one (core needs both or neither of
    `merge` and `match`): every conversation any watches, and direct
    messages when any wants them."""
    channels: list[str] = []
    for config in configs:
        channels += [c for c in _conversations(config.get("channels")) if c not in channels]
    return {
        "channels": channels,
        "direct_messages": any(_on(c.get("direct_messages"), True) for c in configs),
        "rules": [dict(c) for c in configs],
    }


def match(config: Mapping[str, Any], payload: Mapping[str, Any]) -> bool:
    """Whether a trigger with these settings wants this message: a direct
    message unless `direct_messages` is off, or a message in a channel or
    group chat it watches -- there only one that mentions the bot unless
    `only_mentions` is off -- that passes its text filter and is not from a
    person it ignores."""
    ignored = _people(config.get("ignore_from"))
    authors = {
        str(payload.get("author_id") or "").lower(),
        str(payload.get("author_object_id") or "").lower(),
    } - {""}
    if authors & set(ignored):
        return False
    wanted = str(config.get("contains") or "").strip().lower()
    if wanted and wanted not in str(payload.get("text") or "").lower():
        return False
    if payload.get("is_dm"):
        return _on(config.get("direct_messages"), True)
    where = payload.get("channel_id") or payload.get("chat_id")
    if where not in _conversations(config.get("channels")):
        return False
    return bool(payload.get("mentions_bot")) or not _on(config.get("only_mentions"), True)


def check(config: Mapping[str, Any]) -> str | None:
    """Why a trigger's settings are refused as a whole."""
    if not _conversations(config.get("channels")) and not _on(config.get("direct_messages"), True):
        return (
            "Choose at least one channel or group chat to watch, or switch direct messages "
            "on: with neither, this trigger would never fire."
        )
    return None


def render_summary(payload: Mapping[str, Any]) -> str:
    """The plain text the agent's run receives for a new message: where it
    came from, the ids the tools take, who wrote it, its files, and last its
    text, every line quoted with "> ". Every value above the text is one
    line and cut, so nothing a message says can pass for one of them."""
    kind = payload.get("conversation_type")
    if kind == "personal":
        where = "Direct message"
    elif kind == "groupChat":
        where = f"Group chat {one_line(payload.get('chat_name') or payload.get('chat_id'), 100)}"
    else:
        where = (
            f"Team {one_line(payload.get('team_name') or payload.get('team_id'), 100)}, "
            f"channel {one_line(payload.get('channel_name') or 'channel', 100)}"
        )
        if payload.get("in_thread"):
            where += " (in a thread)"
    lines = [
        "Platform: Microsoft Teams",
        f"Where: {where}",
        f"Conversation id: {one_line(payload.get('conversation_id'), 300)}",
        f"Message id: {one_line(payload.get('message_id'), 80)}",
    ]
    if kind == "channel":
        lines.append(
            f"Team id: {one_line(payload.get('team_id'), 300)}; channel id: "
            f"{one_line(payload.get('channel_id'), 300)}"
        )
    lines += [
        (
            "To answer, call teams_reply with this conversation id and message id"
            + (" and this team id" if kind == "channel" else "")
            + "; the answer appears in the same place, in the message's thread."
        ),
        f"From: {one_line(payload.get('author_name'), 100)} "
        f"(user id {one_line(payload.get('author_id'), 300)})",
    ]
    if payload.get("mentions_bot") and kind != "personal":
        lines.append("The message mentions the bot.")
    listed = payload.get("attachments") or []
    if listed:
        lines += ["", "Files (fetch one with teams_get_attachment):"]
        for item in listed[:10]:
            lines.append(f"- {one_line(item.get('name'), 200)}")
    text = str(payload.get("text") or "")
    if payload.get("text_truncated"):
        lines += ["", f"(Text truncated: showing the first {MAX_TEXT_CHARS:,} characters.)"]
    quoted = [f"> {line}" if line else ">" for line in text.splitlines()]
    lines += ["", "Text:", *quoted] if quoted else ["", "Text: (none)"]
    return "\n".join(lines)


def reference_options(refs: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    """The trigger's `channels` choices: channels and group chats the bot
    has heard from."""
    options: list[dict[str, str]] = []
    for ref in refs:
        if ref.get("kind") == "channel":
            team = one_line(ref.get("team_name") or "Team", 100)
            name = one_line(ref.get("name") or "General", 100)
            options.append({"value": str(ref.get("id")), "label": f"{team} / {name}"})
        elif ref.get("kind") == "chat":
            name = one_line(ref.get("name") or ref.get("id"), 100)
            options.append({"value": str(ref.get("id")), "label": f"Group chat: {name}"})
    return sorted(options, key=lambda o: o["label"].lower())
