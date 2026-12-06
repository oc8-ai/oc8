"""Build the Teams app package for one bot: `oc8-teams-<app id>.zip` with
`manifest.json` (this folder's template, the app id and the oc8 address
filled in) and its two icons.

Run from the capa's folder:

    cd capas/teams
    python -m setup.manifest.build --app-id <Microsoft App ID> \\
        --base-url https://oc8.example.com --organisation <organisation id> \\
        [--name "Support bot"] [--out .]

It prints the messaging endpoint to enter on the Azure Bot resource (a Teams
app package has no place for it). Upload the zip in the Teams admin center
(Manage apps -> Upload new app) or with Apps -> Manage your apps -> Upload a
custom app, then add the app to the teams and chats the bot should work in.

The icons are drawn here from the shapes of the capa's `icon.svg` (pure
Python, no image library): a 192 px colour icon and a 32 px white outline
on transparency, as Teams asks for. `--icons` rewrites the copies kept in
this folder.
"""

from __future__ import annotations

import argparse
import io
import json
import re
import struct
import sys
import zipfile
import zlib
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
TEMPLATE = HERE / "manifest.json"
ACCENT = (0x3B, 0x5B, 0xDB)
_GUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


# --- icons ------------------------------------------------------------------


def _inside(x: float, y: float) -> bool:
    """Whether a point of the 16x16 icon.svg canvas is ink: a head, a body,
    and a speech bubble with its tail."""
    head = (x - 4) ** 2 + (y - 4.5) ** 2 <= 4
    shoulders = y <= 11.5 and (x - 4) ** 2 + (y - 11.5) ** 2 <= 9
    torso = 1 <= x <= 7 and 11.5 <= y <= 13
    # The bubble: a rectangle (7,2)-(15,9) with corners rounded by 1.5.
    cx, cy = min(max(x, 8.5), 13.5), min(max(y, 3.5), 7.5)
    bubble = (x - cx) ** 2 + (y - cy) ** 2 <= 2.25
    tail = 10 <= x <= 12 and 9 <= y <= 10.8 and (y - 9) <= (12 - x) * 0.9
    return head or shoulders or torso or bubble or tail


def _coverage(size: int, x: int, y: int, scale: float, offset: float) -> float:
    """The share of pixel (x, y) the icon covers, 4x4 samples."""
    hits = 0
    for sx in range(4):
        for sy in range(4):
            u = ((x + (sx + 0.5) / 4) - offset) / scale
            v = ((y + (sy + 0.5) / 4) - offset) / scale
            hits += _inside(u, v)
    return hits / 16


def _png(size: int, pixel: Callable[[int, int], tuple[int, int, int, int]]) -> bytes:
    rows = b"".join(
        b"\x00" + b"".join(bytes(pixel(x, y)) for x in range(size)) for y in range(size)
    )

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows, 9))
        + chunk(b"IEND", b"")
    )


def color_icon(size: int = 192) -> bytes:
    """The accent colour, the drawing in white across the middle 60 %."""
    scale = size * 0.6 / 16
    offset = size * 0.2

    def pixel(x: int, y: int) -> tuple[int, int, int, int]:
        a = _coverage(size, x, y, scale, offset)
        return (
            round(ACCENT[0] + (255 - ACCENT[0]) * a),
            round(ACCENT[1] + (255 - ACCENT[1]) * a),
            round(ACCENT[2] + (255 - ACCENT[2]) * a),
            255,
        )

    return _png(size, pixel)


def outline_icon(size: int = 32) -> bytes:
    """White on transparency, as Teams wants the outline icon."""
    scale = size * 0.8 / 16
    offset = size * 0.1

    def pixel(x: int, y: int) -> tuple[int, int, int, int]:
        return (255, 255, 255, round(255 * _coverage(size, x, y, scale, offset)))

    return _png(size, pixel)


# --- the package --------------------------------------------------------------


def manifest(
    app_id: str, base_url: str, *, name: str = "oc8 Agent", developer: str = ""
) -> dict[str, Any]:
    """The template with the app id, the address and the name filled in."""
    if not _GUID.fullmatch(app_id):
        raise ValueError("the app id must be the bot's Microsoft App ID, a GUID")
    parts = urlsplit(base_url)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError("the oc8 address must be https://<host>")
    origin = f"https://{parts.hostname}"
    name = " ".join(name.split())[:30] or "oc8 Agent"
    values = {
        "{{APP_ID}}": app_id.lower(),
        "{{BASE_URL}}": origin,
        "{{DOMAIN}}": parts.hostname,
        "{{NAME}}": name,
        "{{DEVELOPER}}": (" ".join(developer.split())[:32] or parts.hostname),
    }

    def fill(value: object) -> object:
        if isinstance(value, str):
            for placeholder, text in values.items():
                value = value.replace(placeholder, text)
            return value
        if isinstance(value, list):
            return [fill(v) for v in value]
        if isinstance(value, dict):
            return {k: fill(v) for k, v in value.items()}
        return value

    filled = fill(json.loads(TEMPLATE.read_text()))
    assert isinstance(filled, dict)
    return filled


def endpoint(base_url: str, organisation: str) -> str:
    """The bot's messaging endpoint: core's webhook for this capa."""
    if not _GUID.fullmatch(organisation):
        raise ValueError("the organisation id must be a GUID")
    host = urlsplit(base_url).hostname
    if not host:
        raise ValueError("the oc8 address must be https://<host>")
    return f"https://{host}/api/v1/events/teams/webhook/{organisation.lower()}"


def package(app_id: str, base_url: str, *, name: str = "oc8 Agent", developer: str = "") -> bytes:
    """The zip Teams takes: manifest.json and the two icons at its root."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "manifest.json",
            json.dumps(manifest(app_id, base_url, name=name, developer=developer), indent=2),
        )
        archive.writestr("color.png", color_icon())
        archive.writestr("outline.png", outline_icon())
    return buffer.getvalue()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the Teams app package for a bot.")
    parser.add_argument("--app-id", help="The Azure Bot's Microsoft App ID.")
    parser.add_argument("--base-url", help="oc8's public address, https://...")
    parser.add_argument("--organisation", help="Your oc8 organisation id.")
    parser.add_argument("--name", default="oc8 Agent", help="The bot's name in Teams.")
    parser.add_argument("--developer", default="", help="Shown as the app's publisher.")
    parser.add_argument("--out", default=".", help="Folder to write the zip to.")
    parser.add_argument("--icons", action="store_true", help="Rewrite this folder's icons.")
    args = parser.parse_args(argv)
    if args.icons:
        (HERE / "color.png").write_bytes(color_icon())
        (HERE / "outline.png").write_bytes(outline_icon())
        return 0
    if not (args.app_id and args.base_url and args.organisation):
        parser.error("--app-id, --base-url and --organisation are required")
    try:
        url = endpoint(args.base_url, args.organisation)
        data = package(args.app_id, args.base_url, name=args.name, developer=args.developer)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    target = Path(args.out) / f"oc8-teams-{args.app_id.lower()}.zip"
    target.write_bytes(data)
    print(f"Wrote {target}")
    print(f"Messaging endpoint for the Azure Bot: {url}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
