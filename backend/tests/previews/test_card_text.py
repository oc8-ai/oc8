"""The files on a held call's card as plain text: where they go, and the
lines a messenger shows (name, size, target; never the images)."""

from __future__ import annotations

import uuid

from oc8 import models as m
from oc8.previews.card import held_files, plain, target_of


def test_the_target_is_the_other_arguments_in_plain_words() -> None:
    assert (
        target_of(
            {"driveId": "b!x", "path": "/Reports/Q3.pptx", "file": "id", "overwrite": True},
            [("file",)],
        )
        == "driveId: b!x · path: /Reports/Q3.pptx"
    )
    assert target_of({"file": "id", "meta": {"a": 1}}, [("file",)]) == ""


def test_free_text_is_left_out_of_the_target_not_cut() -> None:
    long = "Please upload this to the shared folder " * 4
    assert target_of({"folder": "Reports", "note": long, "file": "x"}, [("file",)]) == (
        "folder: Reports"
    )


def test_invisible_and_bidi_characters_never_reach_the_card() -> None:
    # U+202E turns "gpj.exe" around on screen; U+200B hides between letters.
    assert plain("invoice‮gpj.exe", 200) == "invoice gpj.exe"
    assert plain("de​ck.pptx", 200) == "de ck.pptx"
    assert target_of({"path": "/a‮/b", "file": "x"}, [("file",)]) == "path: /a /b"


def test_a_messenger_reads_every_file_as_text() -> None:
    payload = {
        "files": [
            {
                "file_id": str(uuid.uuid4()),
                "name": "deck.pptx",
                "size": 2_500_000,
                "mime_type": "x",
                "resolved": True,
            },
            {"reference": "/workspace/output/gone.pptx", "resolved": False},
        ],
        "file_target": "itemId: 01ABC",
    }
    assert held_files(payload) == (
        [
            ("File 1", "deck.pptx (2.4 MB)"),
            ("File 2", "not resolved: /workspace/output/gone.pptx"),
        ],
        False,
    )
    assert held_files({}) == ([], True)


def test_a_name_that_may_be_cut_is_not_all_there_is_to_know() -> None:
    long = "a" * 200
    entry = {"file_id": "f", "name": long, "size": 1, "resolved": True}
    assert not held_files({"files": [entry]})[1]
    whole = {**entry, "filename": long + ".exe"}
    assert held_files({"files": [whole]}) == ([("File", f"{long}.exe (1 bytes)")], True)
    assert not held_files({"files": ["zz"]})[1]


def test_the_messenger_notice_names_the_file_and_all_of_where_it_goes() -> None:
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
            "arguments": {"itemId": "01", "folder": "x" * 400},
            "files": [{"file_id": "f", "name": "deck.pptx", "size": 900, "resolved": True}],
            "file_target": "itemId: 01",
        },
        status="pending",
    )

    notice = notice_for(approval)

    assert notice.detail == "Replace 01ABC?"
    told = [(each.label, each.value) for each in notice.fields]
    assert ("File", "deck.pptx (900 bytes)") in told and ("folder", "x" * 400) in told
    assert notice.redacted().detail == "" and not notice.redacted().fields
