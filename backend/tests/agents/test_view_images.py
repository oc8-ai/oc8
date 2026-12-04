"""view_images, the control plane's side: it checks again what the shell read,
keeps the bytes out of every text, and keeps the stored transcript bounded."""

from __future__ import annotations

import base64
import json
import struct
from typing import Any

from oc8.agent.view_images import (
    KEEP_VIEWED_IMAGES,
    MAX_IMAGE_BYTES,
    ViewedImage,
    cap_stored_viewed_images,
    cap_viewed_images,
    check_local_result,
    describe,
    drop_viewed_images,
    holds_images,
    image_size,
    queue_viewed_images,
    queued_with_data,
    sniff_image,
    viewed_images_content,
)
from oc8.modelrouter.trim import IMAGE_TOKENS, _cost
from oc8.modelrouter.types import ImagePart, NeutralMessage, TextPart


def png(width: int = 3, height: int = 2, pad: int = 0) -> bytes:
    return (
        b"\x89PNG\r\n\x1a\n"
        + b"\x00\x00\x00\rIHDR"
        + struct.pack(">II", width, height)
        + b"\x08\x02\x00\x00\x00"
        + b"\x00" * pad
    )


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def test_sniffs_png_jpeg_and_webp_by_their_bytes_only() -> None:
    assert sniff_image(png()) == "image/png"
    assert sniff_image(b"\xff\xd8\xff\xe0rest") == "image/jpeg"
    assert sniff_image(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "image/webp"
    assert sniff_image(b"just text, named .png") is None
    assert sniff_image(b"GIF89a") is None


def test_reads_the_size_from_the_header() -> None:
    assert image_size(png(640, 360), "image/png") == (640, 360)
    vp8x = b"RIFF\x00\x00\x00\x00WEBPVP8X" + b"\x00" * 8 + (99).to_bytes(3, "little") * 2
    assert image_size(vp8x, "image/webp") == (100, 100)
    jpeg = b"\xff\xd8" + b"\xff\xc0\x00\x11\x08" + struct.pack(">HH", 20, 30) + b"\x03"
    assert image_size(jpeg, "image/jpeg") == (30, 20)
    assert image_size(b"\x89PNG", "image/png") is None


def test_a_good_result_is_shown_and_its_type_comes_from_the_bytes() -> None:
    result = {
        "images": [
            {"path": "/workspace/tmp/a.png", "content_type": "image/gif", "data_b64": b64(png())}
        ],
        "errors": [],
    }
    checked = check_local_result({"paths": ["/workspace/tmp/a.png"]}, result)
    assert not isinstance(checked, str)
    images, errors = checked
    assert errors == []
    assert images == [ViewedImage("/workspace/tmp/a.png", "image/png", png())]


def test_ten_paths_at_once_are_refused() -> None:
    paths = [f"/workspace/tmp/{i}.png" for i in range(10)]
    checked = check_local_result({"paths": paths}, {"images": [], "errors": []})
    assert isinstance(checked, str)
    assert "at most 4" in checked


def test_more_images_than_the_cap_from_the_shell_are_refused() -> None:
    paths = ["/workspace/a.png"]
    image = {"path": "/workspace/a.png", "data_b64": b64(png())}
    checked = check_local_result({"paths": paths}, {"images": [image] * 5})
    assert isinstance(checked, str)


def test_the_server_never_trusts_the_shell() -> None:
    paths = ["/workspace/a.png", "/workspace/b.png", "/workspace/c.png", "/workspace/d.png"]
    result = {
        "images": [
            # Not an image at all, whatever the shell claims.
            {
                "path": "/workspace/a.png",
                "content_type": "image/png",
                "data_b64": b64(b"#!/bin/sh"),
            },
            # Past the cap once decoded.
            {"path": "/workspace/b.png", "data_b64": b64(png(pad=MAX_IMAGE_BYTES))},
            # Not base64.
            {"path": "/workspace/c.png", "data_b64": "@@not base64@@"},
            # A path the call never named.
            {"path": "/etc/shadow.png", "data_b64": b64(png())},
        ],
        "errors": [
            {"path": "/workspace/d.png", "reason": "'/workspace/d.png' leads outside the workspace"}
        ],
    }
    checked = check_local_result({"paths": paths}, result)
    assert not isinstance(checked, str)
    images, errors = checked
    assert images == []
    reasons = dict(errors)
    assert reasons["/workspace/a.png"] == "not a PNG, JPEG or WebP image"
    assert "larger than 2 MB" in reasons["/workspace/b.png"]
    assert "base64" in reasons["/workspace/c.png"]
    assert reasons["/etc/shadow.png"] == "not one of the paths asked for"
    assert "outside the workspace" in reasons["/workspace/d.png"]
    assert describe(images, errors).startswith("ERROR: no image could be shown.")


def test_an_image_wider_or_taller_than_8000_pixels_is_refused() -> None:
    paths = ["/workspace/wide.png", "/workspace/tall.png", "/workspace/ok.png"]
    result = {
        "images": [
            {"path": "/workspace/wide.png", "data_b64": b64(png(8001, 100))},
            {"path": "/workspace/tall.png", "data_b64": b64(png(100, 9000))},
            {"path": "/workspace/ok.png", "data_b64": b64(png(8000, 8000))},
        ]
    }
    checked = check_local_result({"paths": paths}, result)
    assert not isinstance(checked, str)
    images, errors = checked
    assert [i.path for i in images] == ["/workspace/ok.png"]
    reasons = dict(errors)
    assert reasons["/workspace/wide.png"].startswith(
        "8001x100 pixels; an image may be at most 8000"
    )
    assert reasons["/workspace/tall.png"].startswith("100x9000 pixels")


def test_the_tool_text_names_the_images_and_never_holds_their_bytes() -> None:
    data = png(1280, 720, pad=300)
    text = describe([ViewedImage("/workspace/tmp/s1.png", "image/png", data)], [])
    assert text == (
        "Showing 1 image(s): /workspace/tmp/s1.png (1280x720); they follow as the next message."
    )
    assert b64(data)[:40] not in text


def test_a_turn_of_many_calls_queues_bytes_for_the_newest_four_only() -> None:
    pending: Any = None
    for i in range(10):
        pending = queue_viewed_images(
            pending, [ViewedImage(f"/workspace/{i}.png", "image/png", png())]
        )
    assert [e["path"] for e in pending] == [f"/workspace/{i}.png" for i in range(10)]
    assert [bool(e.get("data_b64")) for e in pending] == [False] * 6 + [True] * 4
    content = viewed_images_content(pending, None)
    assert [p["type"] for p in content].count("image") == KEEP_VIEWED_IMAGES
    assert "[image /workspace/0.png omitted: only the 4 most recent are kept]" in [
        p.get("text") for p in content
    ]


def test_the_transcript_keeps_room_for_the_queued_images() -> None:
    transcript: list[dict[str, Any]] = []
    shown = queue_viewed_images(
        [], [ViewedImage(f"/workspace/old-{k}.png", "image/png", png()) for k in range(4)]
    )
    transcript.append({"role": "user", "content": viewed_images_content(shown, None)})
    pending = queue_viewed_images(
        [], [ViewedImage(f"/workspace/new-{k}.png", "image/png", png()) for k in range(3)]
    )
    assert queued_with_data(pending) == 3
    assert cap_stored_viewed_images(transcript, pending) == 3
    kept = [p["path"] for p in transcript[0]["content"] if p["type"] == "image"]
    assert kept == ["/workspace/old-3.png"]
    # A full queue leaves no image in the stored transcript; nothing queued, four.
    assert cap_stored_viewed_images(transcript, pending + pending) == 1
    assert cap_stored_viewed_images(transcript, None) == 0


def test_no_vision_turns_the_queue_into_an_error_note() -> None:
    pending = queue_viewed_images([], [ViewedImage("/workspace/a.png", "image/png", png())])
    content = viewed_images_content(pending, "this run's model cannot see images.")
    assert content == [
        {
            "type": "text",
            "text": "[view_images: ERROR: this run's model cannot see images. "
            "Not shown: /workspace/a.png.]",
        }
    ]


def _task_image() -> dict[str, Any]:
    return {"type": "image", "data": b64(png()), "content_type": "image/png"}


def test_thirty_views_keep_the_stored_transcript_bounded() -> None:
    transcript: list[dict[str, Any]] = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": [{"type": "text", "text": "see attached"}, _task_image()]},
    ]
    sizes = []
    for i in range(30):
        transcript.append({"role": "assistant", "content": "", "tool_calls": [{"id": f"c{i}"}]})
        transcript.append(
            {"role": "tool", "content": "Showing 4 image(s)", "tool_call_id": f"c{i}"}
        )
        pending = queue_viewed_images(
            [],
            [ViewedImage(f"/workspace/{i}-{k}.png", "image/png", png(pad=2000)) for k in range(4)],
        )
        transcript.append({"role": "user", "content": viewed_images_content(pending, None)})
        cap_viewed_images(transcript)
        sizes.append(len(json.dumps(transcript)))
    images = [
        p
        for msg in transcript
        if isinstance(msg["content"], list)
        for p in msg["content"]
        if p["type"] == "image"
    ]
    # The task's own image plus the four newest viewed ones.
    assert len(images) == 1 + KEEP_VIEWED_IMAGES
    assert images[0].get("source") is None
    assert [p["path"] for p in images[1:]] == [f"/workspace/29-{k}.png" for k in range(4)]
    # Growth after the cap is text only: far below one image per call.
    assert sizes[-1] - sizes[10] < 19 * 2000
    texts = [
        p["text"]
        for m in transcript
        if isinstance(m["content"], list)
        for p in m["content"]
        if p["type"] == "text"
    ]
    assert "[image /workspace/0-0.png omitted: only the 4 most recent are kept]" in texts


def test_dropping_viewed_images_leaves_the_task_images_alone() -> None:
    viewed = viewed_images_content(
        queue_viewed_images([], [ViewedImage("/workspace/a.png", "image/png", png())]), None
    )
    transcript: list[dict[str, Any]] = [
        {"role": "user", "content": [_task_image()]},
        {"role": "user", "content": viewed},
    ]
    assert drop_viewed_images(transcript, "no model that can see images is available.") == 1
    assert transcript[0]["content"] == [_task_image()]
    assert "[image /workspace/a.png not shown: no model that can see images is available.]" in [
        p.get("text") for p in transcript[1]["content"]
    ]
    assert holds_images(transcript)
    assert not holds_images(transcript[1:])


def test_trim_charges_a_flat_cost_per_image() -> None:
    text_only = NeutralMessage(role="user", content=[TextPart(text="look")])
    with_images = NeutralMessage(
        role="user",
        content=[TextPart(text="look"), ImagePart(data=png(pad=10**6), content_type="image/png")]
        * 1
        + [ImagePart(data=png(), content_type="image/png")],
    )
    assert _cost(with_images) - _cost(text_only) == 2 * IMAGE_TOKENS
