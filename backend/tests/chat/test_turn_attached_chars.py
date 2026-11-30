"""A chat turn's run context says how much text its attached files hold, so
the Auto router can judge a dropped document like a pasted one."""

from __future__ import annotations

import uuid

from oc8 import models as m
from oc8.chat.files_kb import attachment_chars
from oc8.chat.service import _build_turn_context


def _file(text: str | None, *, image: bool = False) -> m.FileAttachment:
    return m.FileAttachment(
        tenant_id=uuid.uuid4(),
        owner_type="chat_message",
        owner_id=uuid.uuid4(),
        filename="a.png" if image else "a.txt",
        content_type="image/png" if image else "text/plain",
        size_bytes=10,
        bucket_key="k",
        extracted_text=text,
        is_image=image,
    )


def test_attached_chars_counts_the_text_of_the_turns_files() -> None:
    files = [_file("x" * 700), _file("y" * 300), _file(None), _file("ignored", image=True)]
    assert attachment_chars(files) == 1000
    assert attachment_chars([]) == 0


def _context(**kw: object) -> dict[str, object]:
    session = m.ChatSession(id=uuid.uuid4(), tenant_id=uuid.uuid4(), agent_id=uuid.uuid4())
    return _build_turn_context(
        session=session,
        turn_message="",
        turn_text="",
        turn_role="user",
        transcript_until=None,
        reply_to_message_id=uuid.uuid4(),
        image_attachments=[],
        originating_operator=None,
        operator_role=None,
        chat_channel=None,
        chat_channel_external_id=None,
        role="user",
        mode=None,
        resolved_refs=[],
        extra_context=None,
        **kw,  # type: ignore[arg-type]
    )


def test_the_run_context_carries_the_attached_size() -> None:
    assert _context(attached_chars=15_000)["attached_chars"] == 15_000
    # Nothing attached: no key, as for every run before this existed.
    assert "attached_chars" not in _context()
