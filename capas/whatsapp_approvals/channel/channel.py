"""Render an approval as a WhatsApp message, read a button reply back, and
hand a linked member's sentence or voice message to Oscar.

The second channel exists to prove the seam: core did not change to gain it.
Everything that differs from Telegram lives here, and the differences are real
rather than cosmetic.

**The 24-hour window.** WhatsApp permits free-form messages only within 24 hours
of the person last writing to the business. Outside it, nothing but a
pre-approved template may be sent — and a template's text is fixed at approval
time by Meta, so it can say that a decision is waiting and never what it is.
This channel therefore declares `unsolicited = False` and sends the pointer
form when it cannot know the window is open. That is not a workaround: an
approval raised at 3 a.m. genuinely cannot carry its content here.

**Three buttons, twenty characters.** Interactive replies are capped at three
buttons of twenty characters. An option beyond that is not offered, and the
message says that there are more in oc8; rejecting is always possible.

**Signed webhooks.** Meta signs the raw body with the app secret
(`X-Hub-Signature-256`). It is checked against the bytes as received — parsing
first and re-serialising would compare a signature against something Meta never
sent.

**Only its own number.** One Meta app can deliver for several numbers, and a
customer number (the `whatsapp` capa) may sit next to this one. A delivery
entry for any other `phone_number_id`, or one naming none, is dropped before it
is read: it must never become a team member's decision, link or message.

**The handshake.** Meta registers the callback only after a `GET` with
`hub.mode=subscribe` and the verify token typed into Meta; `handshake` answers
it, comparing the token in constant time with the `whatsapp/verify_token`
secret core resolves into the config.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
from collections.abc import Mapping
from dataclasses import replace
from typing import Any
from urllib.parse import urlsplit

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
logger = logging.getLogger("oc8.plugin.whatsapp_approvals.channel")

CHANNEL_ID = "whatsapp"
API = "https://graph.facebook.com/v21.0"

#: Meta's interactive reply limits. Both are silent: a longer title is rejected
#: for the whole message, extra buttons simply do not appear.
_MAX_BUTTONS = 3
_MAX_BUTTON_TEXT = 20
_MAX_BUTTON_ID = 256
MAX_TEXT = 1024
#: What a mark may look like when it comes back (`ApprovalNotice.mark`).
_MARK = re.compile(r"[A-Za-z0-9_-]{1,32}")

#: WhatsApp's own limit for an audio message.
MAX_AUDIO_BYTES = 16 * 1024 * 1024
#: A voice note recorded in WhatsApp is Opus in Ogg.
_VOICE_MIME = "audio/ogg"
#: Where Meta serves media from (`lookaside.fbsbx.com` today). The download
#: carries the access token, so a URL anywhere else is never fetched.
_MEDIA_HOST_SUFFIXES = ("fbsbx.com", "fbcdn.net", "whatsapp.net")
#: A Cloud API media id is a plain token (digits today); nothing else is put
#: into a Graph API path.
_MEDIA_ID = re.compile(r"[0-9A-Za-z_-]{1,128}")


#: What WhatsApp reads as formatting or makes a link of on its own.
_FORMATTING = re.compile(r"[*_~`]")
_LIVE = re.compile(r"@(?=\w)|:(?=//)|\.(?=[^\W\d])")
#: A list, a numbered list or a quotation. `*` is taken care of above.
_LINE_START = re.compile(r"^([^\S\n]*(?:[->]|\d+\.))(?=\s)", re.MULTILINE)


def _plain(text: str) -> str:
    """A text from outside as it reads: no formatting, nothing to tap on. WhatsApp documents
    no way to switch either off, so a word joiner, which nobody sees, takes the signs
    their meaning."""
    text = _FORMATTING.sub(lambda found: f"\u2060{found.group(0)}\u2060", text)
    text = _LINE_START.sub(lambda found: found.group(0) + "\u2060", text)
    return _LIVE.sub(lambda found: found.group(0) + "\u2060", text)


def _behind_a_bar(text: str) -> list[str]:
    return [f"│ {line}" for line in _plain(text).split("\n")]


def _units(text: str) -> int:
    """Characters as Meta may count them: its documentation does not say which, and there are
    never fewer than of these."""
    return len(text.encode("utf-16-le")) // 2


def render(notice: ApprovalNotice) -> str:
    """The message body, plain text."""
    lines = [_plain(notice.title)]
    if notice.content_withheld:
        lines += [
            "",
            "The content of this request may not go through WhatsApp.",
            "Please open it in oc8 and decide there.",
        ]
        if notice.open_url:
            lines.append(notice.open_url)
        return "\n".join(lines)
    if notice.amount_text:
        lines.append(_plain(notice.amount_text))
    # What is true stands before what somebody says about it, which is the end of the message.
    for field in notice.fields:
        # The bar at every line of a value: no line of it looks like another field.
        lines += ["", f"{_plain(field.label)}:", *_behind_a_bar(field.value)]
    if notice.options and notice.may_approve:
        lines += ["", EACH_APPROVES]
    for number, option in enumerate(notice.options, 1):
        # In full, as a button holds twenty characters.
        lines += ["", f"{number}) {_plain(option.label)}"]
        if option.detail:
            lines += _behind_a_bar(option.detail)
    if notice.record_url:
        # Bare URL, same reasoning as the Telegram renderer: WhatsApp has no
        # markup and auto-links a plain URL.
        lines += ["", notice.record_url]
    if where := _where_to_decide(notice):
        lines += ["", where]
    if notice.detail:
        lines += ["", TEXT_OF_REQUEST, _plain(notice.detail)]
    return "\n".join(lines)


def _size(notice: ApprovalNotice) -> int:
    return _units(render(notice))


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
    return f"{said}: {notice.open_url}" if notice.open_url else f"{said}."


def _button(notice: ApprovalNotice, title: str, verdict: str, option: str = "") -> dict[str, Any]:
    parts = [str(notice.approval_id), verdict, option, notice.mark]
    while not parts[-1]:
        parts.pop()
    return {"type": "reply", "reply": {"id": ":".join(parts), "title": title}}


def _offered(notice: ApprovalNotice) -> list[dict[str, Any]]:
    """A button for the options that fit one, with room kept for "Reject". Meta refuses the
    whole message for a title that is too long; one cut short would stand for something
    nobody read."""
    out: list[dict[str, Any]] = []
    allowed = button_options(notice.options)
    for number, option in enumerate(notice.options, 1):
        title = button_title(number, option)
        button = _button(notice, title, "approve", option.key)
        if (
            len(out) < _MAX_BUTTONS - 1
            and option in allowed
            and option.key
            and ":" not in option.key
            and _units(button["reply"]["id"]) <= _MAX_BUTTON_ID
            and _units(title) <= _MAX_BUTTON_TEXT
        ):
            out.append(button)
        else:
            logger.info("option %r does not fit WhatsApp's three buttons", option.key)
    return out


def buttons(notice: ApprovalNotice) -> list[dict[str, Any]]:
    """Reply buttons, at most three, or none for a withheld notice.

    A withheld notice gets no buttons for the same reason it gets no detail: a
    button reading "Voll erstatten" describes the request perfectly well. A
    plain "Approve" stands only where the request has no options: with some, it
    would leave open which one was meant.
    """
    if notice.content_withheld:
        return []
    reject = _button(notice, "✖️ Reject", "reject")
    if not notice.may_approve:
        return [reject]
    if not notice.options:
        return [_button(notice, "✅ Approve", "approve"), reject]
    return [*_offered(notice), reject]


def _parse_id(data: str) -> tuple[str, str, str | None, str] | None:
    """`<approval-id>:<verdict>[:<option>[:<mark>]]` -> its parts, or None if it is not ours.
    A button from before there were marks has none."""
    if len(data) > _MAX_BUTTON_ID:
        return None
    parts = data.split(":")
    if len(parts) not in (2, 3, 4) or parts[1] not in ("approve", "reject"):
        return None
    option, mark = [*parts[2:], "", ""][:2]
    if mark and not _MARK.fullmatch(mark):
        return None
    return parts[0], parts[1], option or None, mark


def _for_number(value: Mapping[str, Any], phone_number_id: str) -> bool:
    """Whether a delivery's `value` is for the configured number. Failing
    closed: no number configured, no metadata or another id is False."""
    metadata = value.get("metadata")
    if not phone_number_id or not isinstance(metadata, dict):
        return False
    return str(metadata.get("phone_number_id") or "") == phone_number_id


def _entries(update: Mapping[str, Any], *, phone_number_id: str) -> list[dict[str, Any]]:
    """Every message inside a Cloud API webhook for `phone_number_id`, whatever
    it is nested under.

    Meta wraps messages in entry -> changes -> value -> messages, and delivers
    status receipts through the same shape. Walking it defensively is cheaper
    than trusting a structure somebody else versions. A `value` whose
    `metadata.phone_number_id` is not the configured number -- or that names
    none -- is skipped whole (`_for_number`).
    """
    found: list[dict[str, Any]] = []
    for entry in update.get("entry") or []:
        if not isinstance(entry, dict):
            continue
        for change in entry.get("changes") or []:
            if not isinstance(change, dict):
                continue
            value = change.get("value")
            if not isinstance(value, dict) or not _for_number(value, phone_number_id):
                continue
            for message in value.get("messages") or []:
                if isinstance(message, dict):
                    found.append(message)
    return found


def _is_direct(message: Mapping[str, Any]) -> bool:
    """Meta names the group a message was sent in, and says nothing of any other."""
    return not message.get("group_id")


def _is_forwarded(message: Mapping[str, Any]) -> bool:
    context = message.get("context")
    return isinstance(context, dict) and bool(
        context.get("forwarded") or context.get("frequently_forwarded")
    )


def parse_reply(
    update: Mapping[str, Any], *, phone_number_id: str
) -> ChannelDecision | ChannelLink | None:
    """A button reply -> a decision; a plain text -> a possible binding code.
    Only messages for `phone_number_id` count (`_entries`)."""
    for message in _entries(update, phone_number_id=phone_number_id):
        sender = message.get("from")
        if not sender:
            continue
        interactive = message.get("interactive")
        if isinstance(interactive, dict):
            reply = interactive.get("button_reply") or {}
            raw = str(reply.get("id") or "") if isinstance(reply, dict) else ""
            parsed = _parse_id(raw)
            if parsed is not None:
                ident, verdict, option, mark = parsed
                import uuid as _uuid

                try:
                    approval_id = _uuid.UUID(ident)
                except ValueError:
                    continue
                return ChannelDecision(
                    approval_id=approval_id,
                    verdict=verdict,
                    option_key=option,
                    external_id=str(sender),
                    direct=_is_direct(message),
                    mark=mark,
                )
        text = message.get("text")
        # A forwarded word is somebody else's: who passes it on has not asked to be linked.
        if isinstance(text, dict) and not _is_forwarded(message):
            body = str(text.get("body") or "").strip()
            if body and " " not in body:
                return ChannelLink(code=body, external_id=str(sender), direct=_is_direct(message))
    return None


def free_text_from(update: Mapping[str, Any], *, phone_number_id: str) -> ChannelFreeText | None:
    """A sentence or a voice message -> free text for Oscar, or None.

    Asked only after `parse_reply`, so a link code and a button reply keep
    their meaning; what is left of a `text` is a sentence. An `audio` message
    carries a reference to its media and no words, and downloads nothing:
    core fetches it later, and only for a linked member. The sender is `from`,
    the same id a link code binds; the message id (`wamid.…`) is unique, and
    a retried webhook carries the same one. Only messages for
    `phone_number_id` count (`_entries`)."""
    for message in _entries(update, phone_number_id=phone_number_id):
        sender = message.get("from")
        if not sender:
            continue
        message_id = str(message.get("id") or "") or None
        text = message.get("text")
        if isinstance(text, dict):
            body = str(text.get("body") or "").strip()
            if body:
                return ChannelFreeText(
                    text=body,
                    external_id=str(sender),
                    external_message_id=message_id,
                    direct=_is_direct(message),
                )
        audio = message.get("audio")
        if isinstance(audio, dict) and audio.get("id"):
            return ChannelFreeText(
                text="",
                external_id=str(sender),
                external_message_id=message_id,
                direct=_is_direct(message),
                audio_ref=ChannelAudioRef(
                    file_id=str(audio["id"]),
                    mime=str(audio.get("mime_type") or "").strip() or _VOICE_MIME,
                ),
            )
    return None


def _positive(value: Any) -> int | None:
    """A size Meta stated, as a number or a digit string; None otherwise."""
    if isinstance(value, str) and value.isdigit():
        value = int(value)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _is_meta_media_url(url: str) -> bool:
    """An https URL on one of Meta's media hosts (the host or a subdomain)."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and any(
        host == suffix or host.endswith("." + suffix) for suffix in _MEDIA_HOST_SUFFIXES
    )


async def _download(client: httpx.AsyncClient, url: str, *, token: str, limit: int) -> bytes:
    """GET the media into memory, refusing past `limit` bytes -- by the stated
    Content-Length before reading, and by counting while reading, because a
    stated length is only a claim. Errors never carry the URL."""
    async with client.stream(
        "GET", url, headers={"Authorization": f"Bearer {token}"}, follow_redirects=False
    ) as response:
        if response.status_code != 200:
            raise RuntimeError(f"whatsapp media download failed: HTTP {response.status_code}")
        stated = response.headers.get("content-length")
        if stated and stated.isdigit() and int(stated) > limit:
            raise ChannelAudioTooLarge(f"audio is {stated} bytes, more than {limit}")
        received = bytearray()
        async for chunk in response.aiter_bytes():
            received += chunk
            if len(received) > limit:
                raise ChannelAudioTooLarge(f"audio is more than {limit} bytes")
    return bytes(received)


def verify_signature(*, headers: Mapping[str, str], body: bytes, app_secret: str) -> bool:
    """Meta's `X-Hub-Signature-256`, over the RAW body.

    Over the bytes as received, never over a re-serialised parse: a signature
    compared against something Meta did not send fails for everyone or, worse,
    passes for the wrong thing.
    """
    if not app_secret:
        logger.warning("whatsapp app secret is not configured; refusing the call")
        return False
    sent = headers.get("x-hub-signature-256") or headers.get("X-Hub-Signature-256") or ""
    expected = "sha256=" + hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(sent, expected)


def answer_handshake(query: Mapping[str, str], *, verify_token: str) -> str | None:
    """Meta's verification handshake: the `hub.challenge` to echo when
    `hub.mode` is `subscribe` and `hub.verify_token` is `verify_token`
    (compared in constant time), else None. No token configured answers
    nothing: an empty token typed into Meta must not match an unset one."""
    if not verify_token or query.get("hub.mode") != "subscribe":
        return None
    sent = str(query.get("hub.verify_token") or "")
    if not hmac.compare_digest(sent.encode(), verify_token.encode()):
        return None
    challenge = query.get("hub.challenge")
    return str(challenge) if challenge else None


class WhatsAppChannel:
    """Contributed to core as an `ApprovalChannel`."""

    channel_id = CHANNEL_ID
    #: It writes to the sender's own account or number.
    one_to_one = True

    def __init__(
        self,
        *,
        token: str,
        phone_number_id: str,
        app_secret: str = "",
        verify_token: str = "",
        max_classification: str = "public",
        template_name: str = "oc8_approval_waiting",
        template_language: str = "de",
    ) -> None:
        self._token = token
        self._phone_number_id = phone_number_id
        self._app_secret = app_secret
        self._verify_token = verify_token
        self._max_classification = max_classification
        self._template_name = template_name
        self._template_language = template_language

    def capabilities(self) -> ChannelCapabilities:
        # `unsolicited=False` is the honest statement of WhatsApp's 24-hour
        # window: this channel cannot promise to reach somebody with content
        # when it has not heard from them today.
        return ChannelCapabilities(
            max_classification=self._max_classification,
            unsolicited=False,
            supports_options=True,
            max_text=MAX_TEXT,
            returns_mark=True,
        )

    def text_size(self, notice: ApprovalNotice) -> int:
        return _size(notice)

    async def verify_inbound(self, *, headers: Mapping[str, str], body: bytes) -> bool:
        return verify_signature(headers=headers, body=body, app_secret=self._app_secret)

    def parse_inbound(
        self, update: Mapping[str, Any]
    ) -> ChannelDecision | ChannelLink | ChannelFreeText | None:
        number = self._phone_number_id
        return parse_reply(update, phone_number_id=number) or free_text_from(
            update, phone_number_id=number
        )

    def is_direct(self, external_id: str) -> bool:
        """A person is a number, a group is not."""
        return external_id.isdecimal()

    def handshake(self, query: Mapping[str, str]) -> str | None:
        """Meta's `GET` subscription check (`answer_handshake`), with the
        `whatsapp/verify_token` secret from the setup."""
        return answer_handshake(query, verify_token=self._verify_token)

    async def fetch_audio(self, ref: ChannelAudioRef, *, config: Mapping[str, str]) -> bytes:
        """A voice message's audio, the Cloud API way: `GET /{media-id}` for a
        short-lived URL and the size, then that URL with the access token.

        Refuses (`ChannelAudioTooLarge`) above `config["max_bytes"]` or
        WhatsApp's 16 MB for audio, before downloading when Meta states the
        size and by a hard cap on the stream either way. Nothing here logs,
        and no error names the URL or the token."""
        if not _MEDIA_ID.fullmatch(ref.file_id):
            raise RuntimeError("not a WhatsApp media id")
        max_bytes = config.get("max_bytes") or ""
        limit = MAX_AUDIO_BYTES
        if max_bytes.isdigit():
            limit = min(limit, int(max_bytes))
        if ref.size is not None and ref.size > limit:
            raise ChannelAudioTooLarge(f"audio is {ref.size} bytes, more than {limit}")
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(60, connect=10)) as client:
                found = await client.get(
                    f"{API}/{ref.file_id}", headers={"Authorization": f"Bearer {self._token}"}
                )
                if found.status_code != 200:
                    raise RuntimeError(f"whatsapp media lookup failed: HTTP {found.status_code}")
                media = found.json()
                media = media if isinstance(media, dict) else {}
                size = _positive(media.get("file_size"))
                if size is not None and size > limit:
                    raise ChannelAudioTooLarge(f"audio is {size} bytes, more than {limit}")
                url = str(media.get("url") or "")
                if not _is_meta_media_url(url):
                    # The token goes with the download: only to Meta, over https.
                    raise RuntimeError("whatsapp media lookup returned no Meta media url")
                return await _download(client, url, token=self._token, limit=limit)
        except (httpx.HTTPError, ValueError) as exc:
            if isinstance(exc, ChannelAudioTooLarge):
                raise
            raise RuntimeError(f"whatsapp media fetch failed: {type(exc).__name__}") from None

    async def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(
                f"{API}/{self._phone_number_id}/messages",
                json=payload,
                headers={"Authorization": f"Bearer {self._token}"},
            )
        response.raise_for_status()
        result: dict[str, Any] = response.json()
        return result

    async def deliver(self, notice: ApprovalNotice, *, external_id: str) -> str | None:
        if not self.is_direct(external_id):
            return None
        notice = _fitting(notice)
        rows = buttons(notice)
        if not rows:
            # No buttons means nothing to interact with, so a plain text message
            # is the right shape -- and it is also what a withheld notice is.
            payload: dict[str, Any] = {
                "messaging_product": "whatsapp",
                "to": external_id,
                "type": "text",
                "text": {"body": render(notice), "preview_url": False},
            }
        else:
            payload = {
                "messaging_product": "whatsapp",
                "to": external_id,
                "type": "interactive",
                "interactive": {
                    "type": "button",
                    "body": {"text": render(notice)},
                    "action": {"buttons": rows},
                },
            }
        result = await self._post(payload)
        messages = result.get("messages") or []
        first = messages[0] if messages and isinstance(messages[0], dict) else {}
        handle = first.get("id")
        return str(handle) if handle else None

    async def notify_outside_window(self, *, external_id: str) -> str | None:
        """The only thing that may be sent when the 24-hour window is shut.

        A template whose text Meta approved in advance, so it says a decision is
        waiting and nothing about which. Kept separate from `deliver` because the
        two are not interchangeable: sending this when the window is open would
        withhold content for no reason, and sending `deliver` when it is shut
        would simply be rejected.
        """
        if not self.is_direct(external_id):
            return None
        result = await self._post(
            {
                "messaging_product": "whatsapp",
                "to": external_id,
                "type": "template",
                "template": {
                    "name": self._template_name,
                    "language": {"code": self._template_language},
                },
            }
        )
        messages = result.get("messages") or []
        first = messages[0] if messages and isinstance(messages[0], dict) else {}
        handle = first.get("id")
        return str(handle) if handle else None

    async def withdraw(
        self, notice: ApprovalNotice, *, external_id: str, handle: str | None, outcome: str
    ) -> None:
        """WhatsApp cannot edit a sent message, so the close-out is a short
        follow-up rather than a rewrite.

        Sent only when we know this account was told in the first place --
        otherwise it is an answer to a question this person never saw.
        """
        if handle is None or not self.is_direct(external_id):
            return
        said = {"approved": "approved", "rejected": "rejected"}.get(outcome, outcome)
        try:
            await self._post(
                {
                    "messaging_product": "whatsapp",
                    "to": external_id,
                    "type": "text",
                    "text": {"body": f"{_plain(notice.title)}\n\nDecided: {said}."},
                }
            )
        except Exception:
            logger.warning("could not close out a WhatsApp approval", exc_info=True)

    async def say(self, external_id: str, text: str) -> None:
        if not self.is_direct(external_id):
            return
        try:
            await self._post(
                {
                    "messaging_product": "whatsapp",
                    "to": external_id,
                    "type": "text",
                    # WhatsApp's default, stated: a link is never unfurled.
                    "text": {"body": text, "preview_url": False},
                }
            )
        except Exception:
            logger.warning("could not send a WhatsApp reply", exc_info=True)


def build(config: Mapping[str, str]) -> WhatsAppChannel:
    """One tenant's channel from its resolved config. Raises rather than
    returning something that cannot send: an approval quietly not delivered is
    the failure this feature exists to prevent."""
    token = config.get("bot_token") or ""
    if not token:
        raise ValueError("whatsapp_approvals needs an access token (config secret_ref)")
    phone_number_id = config.get("phone_number_id") or ""
    if not phone_number_id:
        raise ValueError("whatsapp_approvals needs a phone_number_id")
    return WhatsAppChannel(
        token=token,
        phone_number_id=phone_number_id,
        app_secret=config.get("app_secret") or "",
        verify_token=config.get("verify_token") or "",
        max_classification=config.get("max_classification") or "public",
        template_name=config.get("template_name") or "oc8_approval_waiting",
        template_language=config.get("template_language") or "de",
    )


def register(contrib: Any) -> None:
    contrib.add_channel(CHANNEL_ID, build)
