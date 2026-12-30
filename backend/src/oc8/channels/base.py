"""What an approval channel plugin has to implement (§5.6).

Three verbs, and the third is the one people forget: a question left standing in
a chat after it has been answered somewhere else is how the same approval gets
answered twice.

Everything is best-effort from core's side. A messenger being unreachable must
never stop an approval from being raised -- the inbox is still there, and an
approval that failed to send is worse than useless if it also failed to exist.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, Protocol, runtime_checkable

from oc8.channels.notice import (
    ApprovalNotice,
    ChannelCapabilities,
    ChannelDecision,
    ChannelFreeText,
    ChannelLink,
)


@runtime_checkable
class ApprovalChannel(Protocol):
    """A place a human can be asked, and can answer from."""

    #: Stable across restarts: it is stored on every binding row and is what an
    #: inbound webhook is addressed to.
    channel_id: str

    def capabilities(self) -> ChannelCapabilities:
        """What this channel may carry and whether it may speak first."""
        ...

    async def deliver(self, notice: ApprovalNotice, *, external_id: str) -> str | None:
        """Show one approver the request. Returns a handle the platform gave the
        message (so `withdraw` can find it again), or None if there is none.

        Raising is allowed and expected -- the caller treats a failure to deliver
        as "this person was not told", logs it, and carries on with the others.
        """
        ...

    async def withdraw(
        self, notice: ApprovalNotice, *, external_id: str, handle: str | None, outcome: str
    ) -> None:
        """Say the question is closed: decided elsewhere, expired, or withdrawn.

        Without this the approval keeps sitting in somebody's chat looking open,
        and the second person to answer it gets told they were too late by a
        system that never bothered to tell them earlier.
        """
        ...

    async def verify_inbound(self, *, headers: Mapping[str, str], body: bytes) -> bool:
        """Is this really from the platform?

        The webhook has no oc8 authentication and cannot have any -- the caller
        is Telegram or Meta, not a user. Each platform signs its calls its own
        way (a secret-token header, an HMAC over the body), so each plugin does
        its own check and core refuses anything that returns False BEFORE
        parsing, let alone acting.

        Must fail closed: a plugin that cannot verify returns False rather than
        trusting the call, because an unauthenticated webhook that reaches the
        decision path is an open door to approving anything.
        """
        ...

    def parse_inbound(
        self, update: Mapping[str, Any]
    ) -> ChannelDecision | ChannelLink | ChannelFreeText | None:
        """What the platform is telling us, in oc8's vocabulary, or None.

        Four answers, not three. A plain sentence a human typed at the bot is a
        `ChannelFreeText` -- `dispatch.process_inbound` routes it to the tenant
        Assistant (design doc 2026-08-31-unified-assistant-telegram-chat). Until
        that slice this had to be `None`, and this signature said so; a plugin
        still returning `None` for free text keeps working exactly as before, it
        just never reaches the Assistant.

        None for everything that is genuinely not one of ours -- a delivery
        receipt, an edited-message event, a platform's own housekeeping.
        Returning None is normal and must never be an error.

        Each says with `direct` whether it was sent in a chat with the bot
        alone. Set it from what the platform says of that chat, never from what
        it does not say. Everything else is refused before it is looked at: a
        group that was linked would read what is meant for one person.

        A voice message is a `ChannelFreeText` with an `audio_ref` (a platform
        file reference, no bytes) and its `external_message_id`. Parsing stays
        synchronous and downloads nothing.
        """
        ...

    # A channel that may only answer (`ChannelCapabilities.unsolicited` False) may also have:
    #
    #     async def notify_outside_window(self, *, external_id: str) -> str | None
    #
    # Core calls it, once per request, for somebody who has not written for a day. It says that
    # something waits in oc8 and nothing about what. Returns the message's handle.

    # Needed to be sent anything, though no Protocol member (a channel without it
    # still loads, and is warned of in the log):
    #
    #     def is_direct(self, external_id: str) -> bool
    #
    # Whether a linked account is a chat with one person alone. Core sends
    # nothing to one that is not, and the app says that it has to be linked
    # again. `return True` for a platform without groups.
    #
    # Needed for approving on the channel, together with `max_text` and `returns_mark` of
    # `ChannelCapabilities` (a channel without it still loads, and offers to reject):
    #
    #     def text_size(self, notice: ApprovalNotice) -> int
    #
    # How long the message for `notice` is as `deliver` would send it, with its labels and its
    # markup, in the unit of `max_text`. Only the channel knows. `deliver` never shortens a
    # message: core does, and takes the approve button away with it.
    #
    # Optional, duck-typed like `say` and `poll`:
    #
    #     one_to_one: bool = True
    #
    # What `say` sends reaches the linked member alone, never a group or a
    # channel. Without it core leaves out what only that member may read.
    #
    #     async def point_to_direct_chat(self, update: Mapping[str, Any]) -> None
    #
    # Say where a message came from that was not direct that one writes to the bot
    # in a direct chat: a fixed sentence, whoever wrote and whatever the message
    # said. Core calls it only with the next one:
    #
    #     def asked_in(self, update: Mapping[str, Any]) -> str | None
    #
    # The group, if somebody there turned to the bot itself, else None: a bot may
    # be given all that people say to each other. Core has each answered at most
    # once an hour.
    #
    #     async def fetch_audio(self, ref: ChannelAudioRef, *, config: Mapping[str, str]) -> bytes
    #
    # The audio behind a voice message's `audio_ref`. Core calls it only from
    # the background voice job (`oc8.channels.voice_job`), and only after the
    # sender resolved to a linked member holding the permission typed text
    # needs -- a stranger never causes a download. `config` is core's limits
    # for this download: `max_bytes`, the most core transcribes; raise
    # `ChannelAudioTooLarge` above it (or above the platform's own limit)
    # without downloading the rest. Any other exception is "could not fetch".
    # A channel without it keeps working: its voice messages are ignored.
    #
    #     def handshake(self, query: Mapping[str, str]) -> str | None
    #
    # The platform's subscription check on the webhook path, a `GET` with no
    # body (Meta's `hub.mode`, `hub.verify_token`, `hub.challenge`): the
    # challenge to echo when `query` is a check this channel agrees to, None
    # otherwise. Compare a token in constant time (`hmac.compare_digest`) and
    # fail closed. Sync or async. Core echoes only a challenge of 1 to 128 of
    # `[A-Za-z0-9_-]` (`oc8.events.webhooks.echoable_challenge`); a channel
    # without it answers every check with 404.


#: How core asks a plugin for a channel. The mapping is the installation's own
#: config with any `secret_ref` already resolved to a value -- resolving secrets
#: is core's job, and a plugin that could read the secret store could read
#: another plugin's credentials.
ChannelFactory = Callable[[Mapping[str, str]], ApprovalChannel]
