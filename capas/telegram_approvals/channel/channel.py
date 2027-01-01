"""Render an approval as a Telegram message, and read a button press back.

Everything Telegram-shaped lives here. Core hands over an `ApprovalNotice` and
gets a `ChannelDecision`; it never learns what an inline keyboard is.

Three things this file is careful about, all of them consequences of Telegram
being somebody else's system:

* **the callback payload is an identifier, never a claim.** A button carries
  only `<approval-id>:<verdict>:<option>:<mark>`, and core still resolves the sender
  to a binding before anything is written. Telegram will happily deliver an
  update from anyone who finds the bot.
* **the approval id is not a secret, and is not treated as one.** Knowing it
  gets you nothing without a binding, which is why the payload can be plain.
* **a message is edited, not deleted, when the question closes.** The approver
  should be able to scroll back and see what they were asked and what happened;
  deleting it leaves them with a decision they cannot account for.
"""

from __future__ import annotations

import hmac
import logging
import re
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

import httpx

from oc8.channels.notice import (
    ApprovalNotice,
    ChannelAudioRef,
    ChannelAudioTooLarge,
    ChannelCapabilities,
    ChannelDecision,
    ChannelFreeText,
    ChannelLink,
)
from oc8.channels.shown import EACH_APPROVES, TEXT_OF_REQUEST, button_options, button_title

# never __name__: `channel/` is a shared folder name across plugins.
logger = logging.getLogger("oc8.plugin.telegram_approvals.channel")

CHANNEL_ID = "telegram"
API = "https://api.telegram.org"

#: Telegram rejects a callback_data over 64 bytes, and silently -- the button
#: simply never fires. With the id as 32 digits and a mark of 10 that leaves 12
#: for an option key; a longer one is named by its place (`_offered`).
_MAX_CALLBACK = 64

#: What a mark may look like when it comes back (`ApprovalNotice.mark`).
_MARK = re.compile(r"[A-Za-z0-9_-]{1,32}")
#: `#2` in the place of an option key: the third option (`ChannelDecision.option_index`).
_PLACE = "#"
_PLACE_OF = re.compile(r"#([0-9]{1,3})")

#: Telegram's own cap is 4096 characters after the markup is read. Counted with the
#: markup here, in UTF-16 units as Telegram counts the parts of a text,
#: and with room for the line `withdraw` adds.
MAX_TEXT = 4096 - 96

#: The Bot API's own download limit: `getFile` refuses a bigger file.
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024

#: A voice note is always Opus in Ogg; an audio file without a type is
#: Telegram's "music", most often an mp3.
_VOICE_MIME = "audio/ogg"
_AUDIO_MIME = "audio/mpeg"


def _escape(text: str) -> str:
    """Telegram's HTML parse mode. Only these three, per its documentation --
    escaping more would show entities to the reader."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


_BOLD = re.compile(r"\*\*(.+?)\*\*")


#: A real email address, left as it is; every other `@` could start a
#: handle Telegram links on its own.
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def _unlink_handles(text: str) -> str:
    """A zero-width joiner after every `@` that is not inside an email
    address, so no `@handle` an agent wrote is linked."""
    out: list[str] = []
    last = 0
    for match in _EMAIL.finditer(text):
        out.append(text[last : match.start()].replace("@", "@\u200d"))
        out.append(match.group(0))
        last = match.end()
    out.append(text[last:].replace("@", "@\u200d"))
    return "".join(out)


def _to_telegram_html(text: str) -> str:
    """Oscar's free-text replies (say()'s payload) come back
    Markdown-flavoured -- `**bold**`, `- ` bullets -- because that is what the
    model was trained to write, not because anything asked for Telegram's
    markup. Sent raw, the reader sees literal asterisks and dashes instead of
    the emphasis they were meant to convey. Escapes HTML first (so nothing in
    the model's own text is mistaken for markup), THEN promotes the one
    construct the model reliably uses to a real `<b>` tag, and normalises a
    leading list dash to a bullet. Deliberately narrow: single-asterisk
    italics and underscores are left alone -- snake_case, multiplication, and
    stray underscores are more common accidental matches than intentional
    italic markup in a data-summary reply."""
    escaped = _escape(text)
    bolded = _BOLD.sub(r"<b>\1</b>", escaped)
    return "\n".join(re.sub(r"^[-*]\s+", "• ", line) for line in bolded.splitlines())


#: What Telegram makes a link, a mention, a hashtag or a command of on its own.
_LIVE = re.compile(r"[@/#$](?=\w)|\.(?=[^\W\d])")


def _plain(text: str) -> str:
    """A text from outside as it reads, and nothing in it to tap on."""
    return _escape(_LIVE.sub(lambda found: found.group(0) + "\u200d", text))


def render(notice: ApprovalNotice, *, decided: str | None = None) -> str:
    """The message body. Readable on a phone, in the reader's own language --
    which means the text core supplied, untranslated and unsummarised.
    `decided`: how, once it is; nobody is asked to do anything any more."""
    closed = decided is not None
    lines = [f"<b>{_plain(notice.title)}</b>"]
    if decided is not None:
        lines.append(f"<i>Decided: {_escape(decided)}</i>")
    if notice.content_withheld:
        lines += [
            "",
            "The content of this request may not go through Telegram.",
            *(() if closed else ("Please open it in oc8 and decide there.",)),
        ]
        if notice.open_url:
            lines.append(_escape(notice.open_url))
        return "\n".join(lines)
    if notice.amount_text:
        lines.append(f"<b>{_plain(notice.amount_text)}</b>")
    # What is true stands before what somebody says about it, which is the end of the message.
    for field in notice.fields:
        # Telegram makes nothing of what stands in `<code>`. The bar at every line of a
        # value: no line of it looks like one of ours.
        value = "\n".join(f"│ {line}" for line in _escape(field.value).split("\n"))
        lines += ["", f"<b>{_plain(field.label)}:</b>", f"<code>{value}</code>"]
    if notice.options and notice.may_approve and not closed:
        lines += ["", EACH_APPROVES]
    for number, option in enumerate(notice.options, 1):
        # In full, as a phone may shorten a button.
        lines += ["", f"<b>{number}) {_plain(option.label)}</b>"]
        if option.detail:
            lines += [f"│ {line}" for line in _plain(option.detail).split("\n")]
    if notice.record_url:
        # A bare URL, deliberately unlabelled: Telegram auto-links it, and a
        # URL needs no label in any language.
        lines += ["", _escape(notice.record_url)]
    if notice.hint:
        # For an editor only (core decides); a hint and a link, never a button:
        # the outward acknowledgement cannot be given in a chat.
        lines += ["", _plain(notice.hint)]
        if notice.hint_url:
            lines.append(_escape(notice.hint_url))
    if not closed and (where := _where_to_decide(notice)):
        lines += ["", where]
    if notice.expires_at is not None:
        lines += ["", f"Expires: {notice.expires_at:%Y-%m-%d %H:%M}"]
    if notice.detail:
        lines += ["", f"<b>{TEXT_OF_REQUEST}</b>", _plain(notice.detail)]
    return "\n".join(lines)


def _size(notice: ApprovalNotice) -> int:
    """UTF-16 units, which is what Telegram counts in."""
    return len(render(notice).encode("utf-16-le")) // 2


def _fitting(notice: ApprovalNotice) -> ApprovalNotice:
    """`notice`, or one that says it is too long and can only be rejected. Core makes a message
    fit (`text_size`); this is for one it did not, as nothing is ever cut in silence."""
    if _size(notice) <= MAX_TEXT:
        return notice
    short = replace(
        notice,
        detail="It is too long to be shown here.",
        amount_text="",
        options=(),
        fields=(),
        record_url="",
        hint="",
        hint_url="",
        may_approve=False,
    )
    if _size(short) <= MAX_TEXT:
        return short
    return replace(short, title="A request waits for your decision.")


def _where_to_decide(notice: ApprovalNotice) -> str:
    """What cannot be answered here, and where it can. Empty when every answer has a button."""
    if not notice.may_approve:
        said = "This can only be approved in oc8"
    elif len(_offered(notice)) < len(notice.options):
        said = "More answers are in oc8"
    else:
        return ""
    return f"{said}: {_escape(notice.open_url)}" if notice.open_url else f"{said}."


def _callback(notice: ApprovalNotice, verdict: str, option: str = "") -> str:
    parts = [notice.approval_id.hex, verdict, option, notice.mark]
    while not parts[-1]:
        parts.pop()
    return ":".join(parts)


def _is_plain_key(key: str) -> bool:
    return bool(key) and ":" not in key and not key.startswith(_PLACE)


def _offered(notice: ApprovalNotice) -> list[dict[str, str]]:
    """A button for every option that may have one. A key that does not fit is named by its
    place, which only the mark makes safe: it covers the options in their order. Without a
    mark such an option stays in oc8 (`_where_to_decide`)."""
    out: list[dict[str, str]] = []
    allowed = button_options(notice.options)
    for place, option in enumerate(notice.options):
        if option not in allowed:
            continue
        data = _callback(notice, "approve", option.key)
        if not _is_plain_key(option.key) or len(data.encode()) > _MAX_CALLBACK:
            data = _callback(notice, "approve", f"{_PLACE}{place}")
            if not notice.mark or len(data.encode()) > _MAX_CALLBACK:
                logger.warning("option %r does not fit a Telegram button", option.key)
                continue
        out.append({"text": button_title(place + 1, option), "callback_data": data})
    return out


def keyboard(notice: ApprovalNotice) -> dict[str, Any] | None:
    """The buttons, or None when there is nothing to press.

    A redacted notice gets NO buttons on purpose: a button labelled "Full
    refund" tells you what the request is about even with the text removed,
    which is exactly what withholding it was for. There is always a way to
    reject, and a plain Approve only where the request has no options: with
    some, it would leave open which one was meant.
    """
    if notice.content_withheld:
        return None
    reject = {"text": "✖️ Reject", "callback_data": _callback(notice, "reject")}
    if not notice.may_approve:
        return {"inline_keyboard": [[reject]]}
    if not notice.options:
        approve = {"text": "✅ Approve", "callback_data": _callback(notice, "approve")}
        return {"inline_keyboard": [[approve, reject]]}
    return {"inline_keyboard": [*([button] for button in _offered(notice)), [reject]]}


def _sender_id(payload: dict[str, Any]) -> Any:
    """Telegram's `from.id`, or None. A message without one cannot be attributed
    to an account, so it cannot be attributed to a person either."""
    who = payload.get("from")
    return who.get("id") if isinstance(who, dict) else None


def _is_private(message: Any) -> bool:
    """Whether `message` stands in its sender's own chat with the bot. Not so in a chat
    the bot only reads along in for a business account."""
    if not isinstance(message, dict) or message.get("business_connection_id"):
        return False
    chat = message.get("chat")
    return isinstance(chat, dict) and chat.get("type") == "private"


def _is_forwarded(message: dict[str, Any]) -> bool:
    return bool(message.get("forward_origin") or message.get("forward_date"))


def parse_callback(data: str) -> tuple[str, str, str | None, str] | None:
    """`<approval-id>:<verdict>[:<option>[:<mark>]]` -> its parts, or None if it is not ours.
    A button from before there were marks has none.

    Returns strings, not a uuid: the caller has to look the approval up anyway
    and parsing it here would only move the failure earlier.
    """
    parts = data.split(":")
    if len(parts) not in (2, 3, 4) or parts[1] not in ("approve", "reject"):
        return None
    option, mark = [*parts[2:], "", ""][:2]
    if mark and not _MARK.fullmatch(mark):
        return None
    return parts[0], parts[1], option or None, mark


def decision_from_update(update: dict[str, Any]) -> tuple[ChannelDecision, str] | None:
    """A Telegram update -> (decision, callback id), or None if it is not one.

    The callback id is returned because Telegram expects it to be acknowledged
    within seconds; an unacknowledged button spins forever on the sender's phone
    and they press it again.
    """
    query = update.get("callback_query")
    if not isinstance(query, dict):
        return None
    parsed = parse_callback(str(query.get("data") or ""))
    if parsed is None:
        return None
    approval_id, verdict, option, mark = parsed
    sender = _sender_id(query)
    if sender is None:
        return None
    import uuid as _uuid

    try:
        approval_uuid = _uuid.UUID(approval_id)
    except ValueError:
        return None
    place = None
    if option is not None and option.startswith(_PLACE):
        found = _PLACE_OF.fullmatch(option)
        if found is None or not mark:
            return None
        option, place = None, int(found.group(1))
    return (
        ChannelDecision(
            approval_id=approval_uuid,
            verdict=verdict,
            option_key=option,
            option_index=place,
            external_id=str(sender),
            direct=_is_private(query.get("message")),
            mark=mark,
        ),
        str(query.get("id") or ""),
    )


def link_code_from_update(update: dict[str, Any]) -> tuple[str, str] | None:
    """A `/start <code>` (or bare code) message -> (code, sender id).

    `/start <payload>` is how Telegram's own deep links work, so an operator can
    hand out a link instead of asking somebody to copy a code into a chat.
    """
    message = update.get("message")
    if not isinstance(message, dict):
        return None
    text = str(message.get("text") or "").strip()
    sender = _sender_id(message)
    if not text or sender is None:
        return None
    if _is_forwarded(message):
        # Somebody else's: who passes it on has not asked to be linked.
        return None
    if text.startswith("/start"):
        parts = text.split(maxsplit=1)
        if len(parts) != 2:
            return None
        text = parts[1].strip()
    if not text or " " in text:
        return None
    return text, str(sender)


def _positive(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def audio_from_update(update: dict[str, Any]) -> ChannelFreeText | None:
    """A `voice` or `audio` message -> free text with no words and a reference
    to its audio, or None. Downloads nothing: core fetches the audio later,
    and only for a linked member.

    `duration` is what the sender's app stated, passed on as it is (core
    treats it as a hint). The message id is unique only within its chat, so
    the chat id is part of it."""
    message = update.get("message")
    if not isinstance(message, dict):
        return None
    sender = _sender_id(message)
    if sender is None:
        return None
    voice = message.get("voice")
    audio = message.get("audio")
    if isinstance(voice, dict):
        media, mime = voice, _VOICE_MIME
    elif isinstance(audio, dict):
        media = audio
        mime = str(audio.get("mime_type") or "").strip() or _AUDIO_MIME
    else:
        return None
    file_id = str(media.get("file_id") or "")
    if not file_id:
        return None
    chat = message.get("chat")
    chat_id = chat.get("id") if isinstance(chat, dict) else None
    message_id = message.get("message_id")
    duration = media.get("duration")
    return ChannelFreeText(
        text="",
        external_id=str(sender),
        direct=_is_private(message),
        external_message_id=(
            f"{chat_id if chat_id is not None else sender}:{message_id}"
            if message_id is not None
            else None
        ),
        audio_ref=ChannelAudioRef(
            file_id=file_id,
            mime=mime,
            duration_s=(
                duration
                if isinstance(duration, int | float) and not isinstance(duration, bool)
                else None
            ),
            size=_positive(media.get("file_size")),
        ),
    )


#: Said in a group, whoever wrote there and whatever it was.
_WRITE_DIRECTLY = "I only answer in a direct chat. Please write to me there."


class TelegramApiError(RuntimeError):
    """A failed Bot API call: the method and what went wrong, never the URL."""

    def __init__(self, method: str, failure: str, description: str = "") -> None:
        super().__init__(f"telegram {method} failed: {failure}")
        self.description = description


def _description(response: httpx.Response) -> str:
    """The Bot API's error text (`{"ok": false, "description": ...}`), lowercased."""
    try:
        body = response.json()
    except ValueError:
        return ""
    return str(body.get("description") or "").lower() if isinstance(body, dict) else ""


async def _download(client: httpx.AsyncClient, url: str, *, limit: int) -> bytes:
    """GET `url` into memory, refusing past `limit` bytes -- by the stated
    Content-Length before reading, and by counting while reading, because a
    stated length is only a claim. Errors never carry the URL: it holds the
    bot token."""
    async with client.stream("GET", url) as response:
        if response.status_code != 200:
            raise RuntimeError(f"telegram file download failed: HTTP {response.status_code}")
        stated = response.headers.get("content-length")
        if stated and stated.isdigit() and int(stated) > limit:
            raise ChannelAudioTooLarge(f"audio is {stated} bytes, more than {limit}")
        received = bytearray()
        async for chunk in response.aiter_bytes():
            received += chunk
            if len(received) > limit:
                raise ChannelAudioTooLarge(f"audio is more than {limit} bytes")
    return bytes(received)


class TelegramChannel:
    """Contributed to core as an `ApprovalChannel`."""

    channel_id = CHANNEL_ID
    #: It writes to the sender's own account or number.
    one_to_one = True

    def __init__(
        self, *, token: str, max_classification: str = "public", webhook_secret: str = ""
    ) -> None:
        self._token = token
        self._max_classification = max_classification
        self._webhook_secret = webhook_secret

    async def verify_inbound(self, *, headers: Mapping[str, str], body: bytes) -> bool:
        """Telegram's own scheme: a secret this deployment chose, echoed back in
        `X-Telegram-Bot-Api-Secret-Token` on every call.

        Fails closed when no secret is configured. An unverified webhook that
        reaches the decision path lets anyone who learns the URL approve
        anything, and the URL is not a secret -- it is in Telegram's logs, in a
        proxy's, and in whatever the operator pasted it into.
        """
        if not self._webhook_secret:
            logger.warning("telegram webhook secret is not configured; refusing the call")
            return False
        sent = headers.get("x-telegram-bot-api-secret-token") or headers.get(
            "X-Telegram-Bot-Api-Secret-Token", ""
        )
        return hmac.compare_digest(sent, self._webhook_secret)

    def parse_inbound(
        self, update: Mapping[str, Any]
    ) -> ChannelDecision | ChannelLink | ChannelFreeText | None:
        pressed = decision_from_update(dict(update))
        if pressed is not None:
            decision, _callback_id = pressed
            return decision
        linked = link_code_from_update(dict(update))
        if linked is not None:
            code, sender = linked
            return ChannelLink(
                code=code, external_id=sender, direct=_is_private(update.get("message"))
            )
        spoken = audio_from_update(dict(update))
        if spoken is not None:
            return spoken
        message = dict(update).get("message")
        if not isinstance(message, dict):
            return None
        text = str(message.get("text") or "").strip()
        sender = _sender_id(message)
        if not text or sender is None:
            return None
        return ChannelFreeText(text=text, external_id=str(sender), direct=_is_private(message))

    def is_direct(self, external_id: str) -> bool:
        """A person's id is a positive number, that of a group or a channel is not."""
        return external_id.isdecimal() and int(external_id) > 0

    def asked_in(self, update: Mapping[str, Any]) -> str | None:
        """Only with a `/start`: in a group the bot may be given what people say to each
        other. And with every button, as only who pressed it sees the answer."""
        query = update.get("callback_query")
        if isinstance(query, dict):
            return str(query.get("id") or "") or None
        message = update.get("message")
        chat = message.get("chat") if isinstance(message, dict) else None
        if not isinstance(chat, dict) or chat.get("type") not in ("group", "supergroup"):
            return None
        is_start = str(message.get("text") or "").strip().startswith("/start")
        return str(chat.get("id")) if is_start else None

    async def point_to_direct_chat(self, update: Mapping[str, Any]) -> None:
        query = update.get("callback_query")
        if isinstance(query, dict):
            await self.acknowledge(str(query.get("id")), _WRITE_DIRECTLY)
            return
        there = update["message"]["chat"]["id"]
        await self._post("sendMessage", {"chat_id": there, "text": _WRITE_DIRECTLY})

    def capabilities(self) -> ChannelCapabilities:
        # `unsolicited=True`: unlike WhatsApp, Telegram lets a bot write to
        # anyone who has ever started it, with no window -- which is what makes
        # an escalation reminder at 3 a.m. possible here and not there.
        return ChannelCapabilities(
            max_classification=self._max_classification,
            unsolicited=True,
            supports_options=True,
            renders_hint=True,
            max_text=MAX_TEXT,
            returns_mark=True,
        )

    def text_size(self, notice: ApprovalNotice) -> int:
        return _size(notice)

    async def _post(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        """One Bot API call. A failure is a `TelegramApiError` naming the
        method and status only, raised `from None`: httpx's own errors quote
        the URL, which holds the bot token, and callers log with the
        traceback (`say`, the poll loop)."""
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.post(f"{API}/bot{self._token}/{method}", json=payload)
        except httpx.HTTPError as exc:
            raise TelegramApiError(method, type(exc).__name__) from None
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError:
            raise TelegramApiError(
                method, f"HTTP {response.status_code}", _description(response)
            ) from None
        body = response.json()
        if not body.get("ok"):
            raise RuntimeError(f"telegram refused {method}: {body.get('description')}")
        return body.get("result") or {}

    async def fetch_audio(self, ref: ChannelAudioRef, *, config: Mapping[str, str]) -> bytes:
        """The voice message's audio: `getFile`, then the file download.

        Refuses (`ChannelAudioTooLarge`) above `config["max_bytes"]` or the
        Bot API's 20 MB, before downloading where a size is known (the
        message's, then getFile's) and by a hard cap on the stream either
        way. Nothing here logs, and no error names a URL: both carry the bot
        token."""
        max_bytes = config.get("max_bytes") or ""
        limit = MAX_DOWNLOAD_BYTES
        if max_bytes.isdigit():
            limit = min(limit, int(max_bytes))
        if ref.size is not None and ref.size > limit:
            raise ChannelAudioTooLarge(f"audio is {ref.size} bytes, more than {limit}")
        try:
            found = await self._post("getFile", {"file_id": ref.file_id})
        except TelegramApiError as exc:
            if "too big" in exc.description:
                raise ChannelAudioTooLarge("telegram says the file is too big") from None
            raise
        size = _positive(found.get("file_size"))
        if size is not None and size > limit:
            raise ChannelAudioTooLarge(f"audio is {size} bytes, more than {limit}")
        file_path = str(found.get("file_path") or "")
        if not file_path:
            raise RuntimeError("telegram getFile returned no file path")
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(60, connect=10)) as client:
                return await _download(
                    client, f"{API}/file/bot{self._token}/{file_path}", limit=limit
                )
        except httpx.HTTPError as exc:
            raise RuntimeError(f"telegram file download failed: {type(exc).__name__}") from None

    async def poll(self, *, offset: int) -> tuple[list[dict[str, Any]], int]:
        """Fetch whatever Telegram has queued since `offset`, for a deployment
        with no public webhook URL to receive on (`oc8.channels.poll`).

        `timeout=0`: a short, non-blocking `getUpdates` call rather than
        Telegram's own long-polling wait -- this runs inside a shared
        scheduler tick alongside other tenants' work, so it must return
        promptly and let the tick's own interval set the polling cadence,
        not hold the connection open itself.

        Returns the raw updates and the next offset to persist -- one past
        the highest `update_id` seen, or `offset` unchanged if nothing was
        new. Telegram's own contract: passing that value back as `offset`
        on the next call is what marks these updates as read.
        """
        result: Any = await self._post("getUpdates", {"offset": offset, "timeout": 0})
        updates: list[dict[str, Any]] = result if isinstance(result, list) else []
        next_offset = offset
        for update in updates:
            update_id = update.get("update_id")
            if isinstance(update_id, int) and update_id + 1 > next_offset:
                next_offset = update_id + 1
        return updates, next_offset

    async def deliver(self, notice: ApprovalNotice, *, external_id: str) -> str | None:
        if not self.is_direct(external_id):
            return None
        notice = _fitting(notice)
        payload: dict[str, Any] = {
            "chat_id": external_id,
            "text": render(notice),
            "parse_mode": "HTML",
            # Never fetched and shown by Telegram, whoever wrote the link.
            "link_preview_options": {"is_disabled": True},
        }
        markup = keyboard(notice)
        if markup is not None:
            payload["reply_markup"] = markup
        result = await self._post("sendMessage", payload)
        message_id = result.get("message_id")
        return str(message_id) if message_id is not None else None

    async def withdraw(
        self, notice: ApprovalNotice, *, external_id: str, handle: str | None, outcome: str
    ) -> None:
        """Edit the message so the buttons are gone and the outcome is on it.

        Without a handle there is nothing to edit -- that happens when the
        approval was announced before this account was bound. Sending a fresh
        "this is decided" message instead would be noise about a question this
        person was never asked.
        """
        if handle is None or not self.is_direct(external_id):
            return
        said = {"approved": "approved", "rejected": "rejected"}.get(outcome, outcome)
        await self._post(
            "editMessageText",
            {
                "chat_id": external_id,
                "message_id": handle,
                "text": render(_fitting(notice), decided=said),
                "parse_mode": "HTML",
                "link_preview_options": {"is_disabled": True},
            },
        )

    async def acknowledge(self, callback_id: str, text: str) -> None:
        """Stop the button spinning on the sender's phone, with a word on what
        happened. Best-effort: the decision is already recorded, and failing here
        must not undo it."""
        try:
            await self._post(
                "answerCallbackQuery", {"callback_query_id": callback_id, "text": text[:200]}
            )
        except Exception:
            logger.warning("could not acknowledge a Telegram callback", exc_info=True)

    async def say(self, external_id: str, text: str) -> None:
        """A reply — used to confirm a binding, refuse one, or carry
        Oscar's own free-text answer for a chat-originated run. HTML parse
        mode via `_to_telegram_html`, same as `deliver`/`withdraw`: the static
        strings this also carries (binding confirm/refuse, park/failure
        notices) have no markup to convert and pass through unchanged."""
        if not self.is_direct(external_id):
            return
        try:
            await self._post(
                "sendMessage",
                {
                    "chat_id": external_id,
                    # Telegram links an `@handle` (a user, a bot, a channel)
                    # on its own, and a reply may carry one an agent wrote;
                    # an email address stays as it is.
                    "text": _unlink_handles(_to_telegram_html(text)),
                    "parse_mode": "HTML",
                    # A link in a reply is never unfurled: Telegram would fetch
                    # it and show what it found, whoever wrote it.
                    "link_preview_options": {"is_disabled": True},
                },
            )
        except Exception:
            logger.warning("could not send a Telegram reply", exc_info=True)


def build(config: Mapping[str, str]) -> TelegramChannel:
    """One tenant's channel, from that installation's resolved config.

    `bot_token` arrives already resolved -- core reads the secret store, not the
    plugin, so a plugin cannot reach another plugin's credentials. A missing
    token raises here rather than at send time: an approval quietly not being
    delivered is the failure this whole feature exists to prevent.
    """
    token = config.get("bot_token") or ""
    if not token:
        raise ValueError("telegram_approvals needs a bot token (config secret_ref)")
    return TelegramChannel(
        token=token,
        max_classification=config.get("max_classification") or "public",
        webhook_secret=config.get("webhook_secret") or "",
    )


def register(contrib: Any) -> None:
    contrib.add_channel(CHANNEL_ID, build)
