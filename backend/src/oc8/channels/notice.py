"""What core hands a channel, and what a channel hands back (§5.6).

Neutral on purpose. Nothing here names a messenger, knows what a button is, or
assumes a decision can be rendered at all — a channel may be a chat with inline
keyboards, a numbered list answered by reply, or an email with two links. Core
describes the DECISION; the plugin decides how it looks.

The classification field is the one that carries weight. An approval's detail
holds customer names, amounts and sometimes retrieved knowledge, and a messenger
is a third party in a jurisdiction oc8 does not choose. A channel declares the
highest classification it may carry; above that line `redacted()` produces the
same notice with the content removed and a sentence saying where to read it.
"""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass, field, replace

#: public < internal < confidential < restricted, the scale the knowledge base
#: and the PDP already use (`authz.pdp`, `models.knowledge`). Named here so a
#: channel's ceiling is comparable with the material it is asked to carry.
CLASSIFICATIONS: tuple[str, ...] = ("public", "internal", "confidential", "restricted")


def outranks(material: str, ceiling: str) -> bool:
    """True when `material` is too sensitive for a channel limited to `ceiling`.

    An unknown value on either side counts as too sensitive. Failing closed is
    the only safe reading: the alternative is that a typo in a channel's config
    silently sends customer data to a chat.
    """
    if material not in CLASSIFICATIONS or ceiling not in CLASSIFICATIONS:
        return True
    return CLASSIFICATIONS.index(material) > CLASSIFICATIONS.index(ceiling)


@dataclass(frozen=True)
class NoticeOption:
    """One answer the approver may pick. `key` is what comes back. `detail` says what it
    means: part of what is approved, so a channel shows it in full with its option."""

    key: str
    label: str
    detail: str = ""


@dataclass(frozen=True)
class NoticeField:
    """One line of what is to be approved. Both parts are text from outside: a channel
    escapes them, so that neither becomes markup, a link or a mention."""

    label: str
    value: str


@dataclass(frozen=True)
class ApprovalNotice:
    approval_id: uuid.UUID
    tenant_id: uuid.UUID
    title: str
    detail: str
    #: Free text, because "value" is not a number in every domain -- a contract
    #: change has no amount and still matters. Empty when there is none.
    amount_text: str = ""
    options: tuple[NoticeOption, ...] = ()
    expires_at: dt.datetime | None = None
    #: The classification of the material in `detail`, decided by core.
    classification: str = "internal"
    #: True once `redacted()` has taken the content out, so a channel can say
    #: "open oc8" rather than pretending the message is complete.
    content_withheld: bool = False
    #: Deep link to the record this request is about, or empty (§6). Empty --
    #: not None -- to match every other optional text field on this frozen
    #: dataclass, so a renderer only ever has to test truthiness.
    record_url: str = ""
    #: A rule suggestion for this recipient, and the link to the agent page
    #: where they can take it. Set per person, only for someone who may edit
    #: the agent; never an accept action (the outward acknowledgement cannot
    #: be given in a chat).
    hint: str = ""
    hint_url: str = ""
    #: What the held call would do, in full and in its order.
    fields: tuple[NoticeField, ...] = ()
    #: Stands for exactly the content shown. A channel puts it into its buttons and hands it
    #: back in `ChannelDecision.mark`; it says nothing to anybody and is no secret.
    mark: str = ""
    #: False: the message offers no way to approve, only to reject and `open_url`. So when
    #: it does not show everything that would be approved.
    may_approve: bool = True
    #: Where the request can be read in full and decided in oc8.
    open_url: str = ""

    def without_content(self, title: str) -> ApprovalNotice:
        """The same request for somebody who may not read what it says
        (`approvals.content`), on this channel or any other: `title` says only
        that there is one."""
        return replace(self.redacted(), title=title, content_withheld=False)

    def redacted(self) -> ApprovalNotice:
        """The same request, announced without saying what it is about.

        Used when the material outranks what a channel may carry. Deliberately
        still SENT: the approver learning that something waits is the whole
        value of the channel, and it is also the only version that can be sent
        outside WhatsApp's 24-hour window, where nothing but a template may go.
        """
        return replace(
            self,
            detail="",
            amount_text="",
            options=(),
            content_withheld=True,
            # The URL names the system, the entity and the record id -- the same
            # disclosure the buttons are withheld for.
            record_url="",
            hint="",
            hint_url="",
            fields=(),
            # Nobody approves what they cannot read, and the mark stands for what is shown.
            mark="",
            may_approve=False,
        )


@dataclass(frozen=True)
class ChannelDecision:
    """What a channel resolved an inbound message to."""

    approval_id: uuid.UUID
    verdict: str  # "approve" | "reject"
    option_key: str | None = None
    #: Instead of `option_key` where a key is too long for a button: the place of the option
    #: in `ApprovalNotice.options`, from 0. It means something only together with a `mark` that
    #: is still the right one, as the options may have changed since.
    option_index: int | None = None
    reason: str | None = None
    #: The far platform's account id, resolved to an oc8 user by the binding.
    external_id: str = ""
    #: Whether the message came from a chat of its sender with the bot alone. Core takes
    #: no other. None: the channel does not say, which is a fault of the capa.
    direct: bool | None = None
    #: The mark of the button that was pressed (`ApprovalNotice.mark`), as it came back: data
    #: from outside. Empty: the button had none, as in messages from before there were marks.
    mark: str = ""


@dataclass(frozen=True)
class ChannelLink:
    """Somebody sent the bot a binding code. Not yet a permission -- core still
    checks the code is live before it means anything."""

    code: str
    external_id: str
    direct: bool | None = None  # as `ChannelDecision.direct`


@dataclass(frozen=True)
class ChannelFreeText:
    """Somebody sent the bot an ordinary message -- not a link code, not a
    decision button tap. Authorization and routing happen entirely in
    oc8.channels.dispatch; this module only describes what was received.

    A voice message carries `audio_ref` and may have empty `text`: core
    fetches and transcribes it in the background, and only for a linked
    member (`oc8.channels.voice_job`). `external_message_id` is the platform's
    id of the message, unique within the channel (e.g. Telegram's chat id and
    message id): a retried delivery of the same message carries the same one,
    which is what keeps a voice message from being transcribed twice."""

    text: str
    external_id: str
    external_message_id: str | None = None
    audio_ref: ChannelAudioRef | None = None
    direct: bool | None = None  # as `ChannelDecision.direct`


@dataclass(frozen=True)
class ChannelAudioRef:
    """A platform's reference to a voice message's audio -- never the bytes.

    `duration_s` is what the sender's app stated and only a hint for the
    reservation; `size` lets core refuse an oversized file without
    downloading it. Fetched through the channel's optional `fetch_audio`."""

    file_id: str
    mime: str
    duration_s: float | None = None
    size: int | None = None


class ChannelAudioTooLarge(ValueError):
    """Raised by a channel's `fetch_audio` when the audio is above the
    `max_bytes` core asked for, or above the platform's own download limit."""


@dataclass(frozen=True)
class ChannelCapabilities:
    """What a channel can and may do, declared by its plugin.

    `max_classification` defaults to `public`, the most restrictive value on the
    scale -- which means a fresh channel carries no content at all until an
    operator widens it, since approvals are `internal` by default. That is the
    intended friction: the failure mode of the convenient default is customer
    data in a chat nobody meant to send it to, and nobody notices that until it
    matters.

    `unsolicited` is false for a channel that may only reply inside a window the
    user opened (WhatsApp's 24 hours). It is not a limitation to work around --
    it decides whether an escalation reminder at 3 a.m. can carry content at all.
    """

    max_classification: str = "public"
    unsolicited: bool = True
    supports_options: bool = True
    #: True for a channel that renders `ApprovalNotice.hint`; core looks a hint
    #: up only for those.
    renders_hint: bool = False
    #: The longest message `deliver` can show whole, in what the platform counts (characters,
    #: UTF-16 units, bytes): with `text_size` (`channels.base`) core measures a notice in the
    #: same. 0: not stated, and nothing can be approved there.
    max_text: int = 0
    #: True for a channel that hands `ApprovalNotice.mark` back in `ChannelDecision.mark`.
    #: Nothing can be approved on any other: which content a button stood under is unknown.
    returns_mark: bool = False
    metadata: dict[str, str] = field(default_factory=dict)
