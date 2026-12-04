"""The file on a held call's card as plain text: where it goes, and the
line a messenger shows (name, size, target; never the images)."""

from __future__ import annotations

import uuid

from oc8 import models as m
from oc8.previews.card import file_line, target_of


def test_the_target_is_the_other_arguments_in_plain_words() -> None:
    assert (
        target_of(
            {"driveId": "b!x", "path": "/Reports/Q3.pptx", "file": "id", "overwrite": True},
            [("file",)],
        )
        == "driveId: b!x · path: /Reports/Q3.pptx"
    )
    assert target_of({"file": "id", "meta": {"a": 1}}, [("file",)]) == ""


def test_a_messenger_reads_the_file_as_text() -> None:
    payload = {
        "file": {
            "file_id": str(uuid.uuid4()),
            "name": "deck.pptx",
            "size": 2_500_000,
            "mime_type": "x",
            "target": "itemId: 01ABC",
        },
        "previews": [str(uuid.uuid4())],
    }
    assert file_line(payload) == "File: deck.pptx (2.4 MB) → itemId: 01ABC"
    assert file_line({}) == ""


def test_the_messenger_notice_carries_the_file_line() -> None:
    from oc8.channels.dispatch import notice_for

    approval = m.ApprovalRequest(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        action_type="tool_send",
        title="Erika wants to call files_update_content",
        detail="Replace 01ABC?",
        payload={
            "tool": "files_update_content",
            "file": {"file_id": "f", "name": "deck.pptx", "size": 900, "target": "itemId: 01"},
        },
        status="pending",
    )

    notice = notice_for(approval)

    assert notice.detail == "Replace 01ABC?\nFile: deck.pptx (900 bytes) → itemId: 01"
    assert notice.redacted().detail == ""
