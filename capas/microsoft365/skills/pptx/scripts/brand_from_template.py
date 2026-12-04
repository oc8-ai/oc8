"""Read a company template's brand (colors, fonts, logo) as a theme for deck_kit.js.

    python brand_from_template.py template.potx [--logo-out /workspace/tmp/logo.png]

Prints JSON: {"theme": {...}, "logo": "<path>" | null[, "fontNote": "..."]}. Pass it on:

    const brand = JSON.parse(fs.readFileSync("/workspace/tmp/brand.json", "utf8"));
    const deck = createDeck({ title: "…", theme: brand.theme, logo: brand.logo || undefined });

Colors come from the template's theme (accent1-4, dk1/dk2, lt1/lt2), fonts from its
major (headings) and minor (body) Latin fonts. The logo is the largest small picture
(not a background) on the slide master, else on the first layout, preferring the top or
bottom band; without --logo-out it is written to
/workspace/tmp/<template>-logo.<ext>. The template is only read, never changed.
"""

from __future__ import annotations

import argparse
import json
import posixpath
import sys
import zipfile
from pathlib import Path

from defusedxml import ElementTree

NS = {
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "p": "http://schemas.openxmlformats.org/presentationml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "rel": "http://schemas.openxmlformats.org/package/2006/relationships",
}
R_EMBED = f"{{{NS['r']}}}embed"
R_ID = f"{{{NS['r']}}}id"
RT = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"

# Fonts the office runtime renders at their true width (installed, or a metric-compatible twin).
TRUE_WIDTH_FONTS = {
    "arial", "helvetica", "liberation sans", "times new roman", "times", "liberation serif",
    "courier new", "courier", "liberation mono", "dejavu sans", "dejavu serif",
    "dejavu sans mono", "noto sans", "noto serif", "noto mono",
}  # fmt: skip
RASTER = {".png": "png", ".jpg": "jpg", ".jpeg": "jpg", ".gif": "gif"}


def _xml(z: zipfile.ZipFile, name: str):
    return ElementTree.fromstring(z.read(name))


def _rels(z: zipfile.ZipFile, part: str) -> dict[str, tuple[str, str]]:
    """rId -> (type, target part name) for a part."""
    folder, base = posixpath.split(part)
    rels_name = posixpath.join(folder, "_rels", base + ".rels")
    if rels_name not in z.namelist():
        return {}
    out = {}
    for rel in _xml(z, rels_name).findall("rel:Relationship", NS):
        if rel.get("TargetMode") == "External":
            continue
        target = posixpath.normpath(posixpath.join(folder, rel.get("Target", "")))
        out[rel.get("Id")] = (rel.get("Type", ""), target.lstrip("/"))
    return out


def _first_of(rels: dict[str, tuple[str, str]], kind: str) -> str | None:
    return next((t for k, t in rels.values() if k == RT + kind), None)


def _master(z: zipfile.ZipFile) -> str:
    pres = "ppt/presentation.xml"
    rels = _rels(z, pres)
    first = _xml(z, pres).find("p:sldMasterIdLst/p:sldMasterId", NS)
    if first is not None and first.get(R_ID) in rels:
        return rels[first.get(R_ID)][1]
    master = _first_of(rels, "slideMaster")
    if not master:
        sys.exit("Error: the file has no slide master; is it a PowerPoint template?")
    return master


def _color(scheme, name: str) -> str | None:
    slot = scheme.find(f"a:{name}", NS)
    if slot is None:
        return None
    srgb = slot.find("a:srgbClr", NS)
    if srgb is not None:
        return srgb.get("val", "").upper() or None
    sys_clr = slot.find("a:sysClr", NS)
    if sys_clr is not None:
        last = sys_clr.get("lastClr", "").upper()
        return last or {"windowText": "000000", "window": "FFFFFF"}.get(sys_clr.get("val", ""))
    return None


def _luminance(hex_color: str) -> float:
    r, g, b = (int(hex_color[i : i + 2], 16) / 255 for i in (0, 2, 4))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _mix(a: str, b: str, share_of_b: float) -> str:
    out = ""
    for i in (0, 2, 4):
        x, y = int(a[i : i + 2], 16), int(b[i : i + 2], 16)
        out += f"{round(x + (y - x) * share_of_b):02X}"
    return out


def _theme(z: zipfile.ZipFile, master: str) -> tuple[dict[str, str], list[str]]:
    theme_part = _first_of(_rels(z, master), "theme")
    if not theme_part:
        sys.exit("Error: the slide master has no theme")
    root = _xml(z, theme_part)
    scheme = root.find("a:themeElements/a:clrScheme", NS)
    fonts = root.find("a:themeElements/a:fontScheme", NS)
    theme: dict[str, str] = {"name": root.get("name") or "Template"}
    if scheme is not None:
        for key, slot in (
            ("primary", "accent1"),
            ("secondary", "accent2"),
            ("tertiary", "accent3"),
            ("quaternary", "accent4"),
        ):
            if value := _color(scheme, slot):
                theme[key] = value
        dk1, dk2 = _color(scheme, "dk1"), _color(scheme, "dk2")
        lt1, lt2 = _color(scheme, "lt1"), _color(scheme, "lt2")
        # The dark slides carry white text: take dk2 unless it is too light for that.
        dark = dk2 if dk2 and _luminance(dk2) < 0.35 else dk1
        if dark:
            theme["dark"] = dark
        if dk1:
            theme["text"] = dk1
            theme["muted"] = _mix(dk1, lt1 or "FFFFFF", 0.38)
        if lt2:
            theme["surface"] = lt2
    notes = []
    if fonts is not None:
        for key, path in (("headFont", "a:majorFont/a:latin"), ("bodyFont", "a:minorFont/a:latin")):
            latin = fonts.find(path, NS)
            face = (latin.get("typeface") if latin is not None else "") or ""
            if face:
                theme[key] = face
                if face.lower() not in TRUE_WIDTH_FONTS and face not in notes:
                    notes.append(face)
    return theme, notes


def _slide_size(z: zipfile.ZipFile) -> tuple[int, int]:
    size = _xml(z, "ppt/presentation.xml").find("p:sldSz", NS)
    if size is None:
        return 12192000, 6858000  # 16:9 default
    return int(size.get("cx", 12192000)), int(size.get("cy", 6858000))


def _pictures(z: zipfile.ZipFile, part: str, slide: tuple[int, int]) -> list[str]:
    """Image parts of a part's logo-like pictures, best first.

    A logo is small (at most 40% of the slide; a background or photo is not) and sits
    in the top or bottom band, which wins over a larger picture mid-slide.
    """
    rels = _rels(z, part)
    width, height = slide
    found = []
    for pic in _xml(z, part).iter(f"{{{NS['p']}}}pic"):
        blip = pic.find(".//a:blip", NS)
        off = pic.find("p:spPr/a:xfrm/a:off", NS)
        ext = pic.find("p:spPr/a:xfrm/a:ext", NS)
        if blip is None or blip.get(R_EMBED) not in rels or off is None or ext is None:
            continue  # no extent of its own: cannot tell a logo from a background
        target = rels[blip.get(R_EMBED)][1]
        if Path(target).suffix.lower() not in RASTER or target not in z.namelist():
            continue  # EMF/SVG-only art: deck_kit cannot place it
        cx, cy = int(ext.get("cx", 0)), int(ext.get("cy", 0))
        if not cx or not cy or cx * cy > 0.4 * width * height:
            continue
        middle = int(off.get("y", 0)) + cy / 2
        in_band = middle < height * 0.25 or middle > height * 0.75
        found.append((in_band, cx * cy, target))
    return [target for *_, target in sorted(found, reverse=True)]


def _logo(z: zipfile.ZipFile, master: str, template: Path, out: str | None) -> str | None:
    slide = _slide_size(z)
    candidates = _pictures(z, master, slide)
    if not candidates:
        first_layout = _first_of(_rels(z, master), "slideLayout")
        candidates = _pictures(z, first_layout, slide) if first_layout else []
    if not candidates:
        return None
    image = candidates[0]
    ext = RASTER[Path(image).suffix.lower()]
    if out:
        dest = Path(out)
        if dest.suffix.lower() not in [k for k, v in RASTER.items() if v == ext]:
            dest = dest.with_suffix("." + ext)  # keep the image's real type
    else:
        folder = Path("/workspace/tmp") if Path("/workspace/tmp").is_dir() else Path.cwd()
        dest = folder / f"{template.stem}-logo.{ext}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(z.read(image))
    return str(dest)


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("template", help=".potx or .pptx")
    ap.add_argument("--logo-out", help="where to write the logo (default: /workspace/tmp)")
    a = ap.parse_args()

    template = Path(a.template)
    try:
        z = zipfile.ZipFile(template)
    except (OSError, zipfile.BadZipFile) as exc:
        sys.exit(f"Error: cannot open {template} as a .potx/.pptx: {exc}")
    with z:
        if "ppt/presentation.xml" not in z.namelist():
            sys.exit(f"Error: {template} is not a PowerPoint file (no ppt/presentation.xml)")
        master = _master(z)
        theme, odd_fonts = _theme(z, master)
        result: dict[str, object] = {"theme": theme, "logo": _logo(z, master, template, a.logo_out)}
    if odd_fonts:
        result["fontNote"] = (
            f"{' and '.join(odd_fonts)} {'is' if len(odd_fonts) == 1 else 'are'} not installed"
            " here: the render check uses a substitute"
            " of another width, so keep text well inside the kit's limits. PowerPoint shows the"
            " real font on machines that have it."
        )
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
