"""Build a deck on a company template's own layouts (.potx or .pptx), from a JSON spec.

    python template_deck.py template.potx --list-layouts
    python template_deck.py template.potx spec.json -o /workspace/output/deck.pptx

spec.json:
    {"slides": [
      {"layout": "Title Slide", "title": "Q1 review", "subtitle": "April 2027"},
      {"layout": "Title and Content", "title": "Revenue grew 18%",
       "bullets": ["Three new regions", {"text": "Two of them profitable", "level": 1}],
       "notes": "Speaker notes"},
      {"layout": "Title Only", "title": "By region",
       "table": {"header": ["Region", "Revenue"], "rows": [["North", "1.2M"]]}},
      {"layout": "Picture with Caption", "title": "New office",
       "image": "/workspace/input/office.jpg"}
    ], "keep_template_slides": false}

Each slide fills its layout's title, subtitle, body, table and picture placeholders. A
table (at most 12 rows, 8 columns) goes into a table or content placeholder, an image
into a picture placeholder, shown whole ("image_fit": "fill" crops it to fill instead);
without one they are placed in the layout's body area. Placeholders left unused are
removed, so no "Click to add text" shows. The template's own sample slides are dropped
unless "keep_template_slides" is true. The output is always a .pptx; the template is
never changed.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import zipfile
from pathlib import Path

from lxml.etree import SubElement
from PIL import Image
from pptx import Presentation
from pptx.enum.shapes import PP_PLACEHOLDER
from pptx.oxml.ns import qn
from pptx.shapes.placeholder import TablePlaceholder
from pptx.util import Emu, Pt

TITLE = {PP_PLACEHOLDER.TITLE, PP_PLACEHOLDER.CENTER_TITLE}
SUBTITLE = {PP_PLACEHOLDER.SUBTITLE}
BODY = {PP_PLACEHOLDER.BODY, PP_PLACEHOLDER.OBJECT}
TABLE = {PP_PLACEHOLDER.TABLE}
PICTURE = {PP_PLACEHOLDER.PICTURE}
SLIDE_KEYS = {"layout", "title", "subtitle", "bullets", "table", "image", "image_fit", "notes"}
MAX_TABLE_ROWS, MAX_TABLE_COLS = 12, 8
P14 = "{http://schemas.microsoft.com/office/powerpoint/2010/main}"
P14_SECTIONS, P14_SLD_ID_LST, P14_SLD_ID = P14 + "sectionLst", P14 + "sldIdLst", P14 + "sldId"
TEMPLATE_CT = b"application/vnd.openxmlformats-officedocument.presentationml.template.main+xml"
PRESENTATION_CT = (
    b"application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"
)


def _open(template: Path, scratch: Path):
    """Open a .pptx or .potx; a template's content type is switched to a presentation's."""
    copy = scratch / "template.pptx"
    try:
        with (
            zipfile.ZipFile(template) as src,
            zipfile.ZipFile(copy, "w", zipfile.ZIP_DEFLATED) as dst,
        ):
            for item in src.infolist():
                data = src.read(item.filename)
                if item.filename == "[Content_Types].xml":
                    data = data.replace(TEMPLATE_CT, PRESENTATION_CT)
                dst.writestr(item, data)
    except (OSError, zipfile.BadZipFile) as exc:
        sys.exit(f"Error: cannot open {template} as a .potx/.pptx: {exc}")
    return Presentation(str(copy))


def _layouts(prs):
    return [layout for master in prs.slide_masters for layout in master.slide_layouts]


def _kinds(layout) -> str:
    names = []
    for ph in layout.placeholders:
        kind = ph.placeholder_format.type
        for label, group in (
            ("title", TITLE),
            ("subtitle", SUBTITLE),
            ("body", BODY),
            ("table", TABLE),
            ("picture", PICTURE),
        ):
            if kind in group:
                names.append(label)
    return "+".join(names) or "-"


def _layout_list(prs, with_slides: bool = False) -> str:
    lines = []
    for layout in _layouts(prs):
        line = f"  {layout.name!r}: {_kinds(layout)}"
        used = [str(n) for n, s in enumerate(prs.slides, 1) if s.slide_layout == layout]
        if with_slides and used:
            line += f" (used by slide {', '.join(used)})"
        lines.append(line)
    return "\n".join(lines)


def _find_layout(prs, name: str):
    layouts = _layouts(prs)
    for match in (lambda x: x.name == name, lambda x: x.name.casefold() == name.casefold()):
        found = [x for x in layouts if match(x)]
        if found:
            return found[0]
    sys.exit(f"Error: no layout named {name!r}. Layouts in this template:\n{_layout_list(prs)}")


def _drop_template_slides(prs) -> int:
    """Remove the template's slides with everything that points at them."""
    pres = prs.part._element
    for show_list in pres.findall(qn("p:custShowLst")):  # custom shows name the old slides
        pres.remove(show_list)
    for sections in pres.iter(P14_SECTIONS):  # so do sections; drop the whole extension
        ext = sections.getparent()
        ext.getparent().remove(ext)
    ids = prs.slides._sldIdLst
    dropped = 0
    for sld_id in list(ids):
        ids.remove(sld_id)
        prs.part.drop_rel(sld_id.rId)
        dropped += 1
    return dropped


def _add_new_slides_to_sections(prs) -> None:
    """A kept template with sections: the new slides join its last section."""
    for sections in prs.part._element.iter(P14_SECTIONS):
        listed = {el.get("id") for el in sections.iter(P14_SLD_ID)}
        if not len(sections):
            continue
        last = sections[-1].find(P14_SLD_ID_LST)
        if last is None:
            last = SubElement(sections[-1], P14_SLD_ID_LST)
        for sld_id in prs.slides._sldIdLst:
            if str(sld_id.id) not in listed:
                SubElement(last, P14_SLD_ID, id=str(sld_id.id))


def _default_area(slide, prs):
    """(left, top, width, height) below the title, for a layout without a body placeholder."""
    width, height = prs.slide_width, prs.slide_height
    margin = int(width * 0.06)
    top = int(height * 0.25)
    title = slide.shapes.title
    if title is not None and title.top is not None:
        top = max(top, title.top + title.height + int(height * 0.03))
    return margin, top, width - 2 * margin, height - top - int(height * 0.1)


def _fill_text(ph, items) -> None:
    tf = ph.text_frame
    for i, item in enumerate(items):
        if isinstance(item, dict):
            text, level = item.get("text", ""), item.get("level", 0)
        else:
            text, level = item, 0
        para = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        para.text = str(text)
        para.level = max(0, min(int(level), 8))


def _fill_table(frame, spec) -> None:
    header, rows = spec.get("header") or [], spec.get("rows") or []
    table = frame.table
    size = Pt(14 if len(rows) + bool(header) <= 7 else 11)
    for r, row in enumerate(([header] if header else []) + rows):
        for c in range(len(table.columns)):
            cell = table.cell(r, c)
            cell.text = str(row[c]) if c < len(row) else ""
            for para in cell.text_frame.paragraphs:
                for run in para.runs:
                    run.font.size = size
    table.first_row = bool(header)


def _table_shape(spec, n):
    if not isinstance(spec, dict) or not (spec.get("header") or spec.get("rows")):
        sys.exit(f"Error: slide {n}: table needs {{header: [...], rows: [[...], ...]}}")
    header, rows = spec.get("header") or [], spec.get("rows") or []
    if not isinstance(header, list) or not isinstance(rows, list):
        sys.exit(f"Error: slide {n}: table header must be a list and rows a list of lists")
    for i, row in enumerate(rows, 1):
        if not isinstance(row, list):
            sys.exit(f"Error: slide {n}: table row {i} must be a list of cells, not {row!r:.60}")
    cols = max(len(r) for r in ([header] if header else []) + rows)
    if len(rows) > MAX_TABLE_ROWS:
        sys.exit(
            f"Error: slide {n}: the table has {len(rows)} rows; at most {MAX_TABLE_ROWS} fit."
            " Split the table across slides."
        )
    if cols > MAX_TABLE_COLS:
        sys.exit(
            f"Error: slide {n}: the table has {cols} columns; at most {MAX_TABLE_COLS} fit."
            " Split the table or drop columns."
        )
    return len(rows) + bool(header), cols


def _fit(image: Path, area):
    left, top, width, height = area
    with Image.open(image) as im:
        w, h = im.size
    scale = min(width / w, height / h)
    cx, cy = int(w * scale), int(h * scale)
    return Emu(left + (width - cx) // 2), Emu(top + (height - cy) // 2), Emu(cx), Emu(cy)


def _build_slide(prs, spec: dict, n: int) -> str:
    if not isinstance(spec, dict) or "layout" not in spec:
        sys.exit(f'Error: slide {n} needs a "layout" (see --list-layouts)')
    unknown = set(spec) - SLIDE_KEYS
    if unknown:
        sys.exit(f"Error: slide {n}: unknown key(s) {sorted(unknown)}; use {sorted(SLIDE_KEYS)}")
    layout = _find_layout(prs, str(spec["layout"]))
    slide = prs.slides.add_slide(layout)
    phs = {ph.placeholder_format.idx: ph for ph in slide.placeholders}
    used: set[int] = set()

    def take(kinds):
        for idx, ph in phs.items():
            if idx not in used and ph.placeholder_format.type in kinds:
                used.add(idx)
                return ph
        return None

    def need(ph, what):
        if ph is None:
            sys.exit(
                f"Error: slide {n}: layout {layout.name!r} has no place for {what}. "
                f"Pick another layout:\n{_layout_list(prs)}"
            )
        return ph

    def free_area(what):
        """The body area for a table or image that has no placeholder of its own."""
        body = take(BODY)
        if body is not None:
            return body.left, body.top, body.width, body.height
        if any(p.placeholder_format.type in BODY for p in phs.values()):
            need(None, f"{what} beside the other content")  # its one body area is taken
        return _default_area(slide, prs)

    if spec.get("title"):
        need(take(TITLE), "a title").text_frame.text = str(spec["title"])
    if spec.get("subtitle"):
        ph = take(SUBTITLE) or (take(BODY) if not spec.get("bullets") else None)
        need(ph, "a subtitle").text_frame.text = str(spec["subtitle"])
    if spec.get("bullets"):
        bullets = spec["bullets"]
        _fill_text(need(take(BODY), "bullets"), [bullets] if isinstance(bullets, str) else bullets)
    if spec.get("table"):
        rows, cols = _table_shape(spec["table"], n)
        ph = take(TABLE) or take({PP_PLACEHOLDER.OBJECT})
        if ph is not None:
            frame = TablePlaceholder(ph._element, ph._parent).insert_table(rows, cols)
        else:
            left, top, width, height = free_area("a table")
            frame = slide.shapes.add_table(
                rows, cols, left, top, width, Emu(min(height, rows * Pt(30)))
            )
        _fill_table(frame, spec["table"])
    if spec.get("image"):
        image = Path(str(spec["image"]))
        if not image.is_file():
            sys.exit(f"Error: slide {n}: image {image} does not exist")
        fit = spec.get("image_fit", "fit")
        if fit not in ("fit", "fill"):
            sys.exit(f'Error: slide {n}: image_fit must be "fit" (whole image) or "fill" (crop)')
        ph = take(PICTURE)
        if ph is not None:
            box = ph.left, ph.top, ph.width, ph.height
            pic = ph.insert_picture(str(image))
            if fit == "fit":  # python-pptx crops to fill; show the whole image instead
                pic.crop_left = pic.crop_right = pic.crop_top = pic.crop_bottom = 0.0
                pic.left, pic.top, pic.width, pic.height = _fit(image, box)
        else:
            slide.shapes.add_picture(str(image), *_fit(image, free_area("an image")))
    # Remove every placeholder nothing filled (it would show the layout's prompt text).
    for ph in list(slide.placeholders):
        empty_text_box = ph._element.tag.endswith("}sp") and not (
            ph.has_text_frame and ph.text_frame.text.strip()
        )
        if empty_text_box:
            ph._element.getparent().remove(ph._element)
    if spec.get("notes"):
        slide.notes_slide.notes_text_frame.text = str(spec["notes"])
    return layout.name


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("template", help=".potx or .pptx")
    ap.add_argument("spec", nargs="?", help='JSON file with {"slides": [...]}')
    ap.add_argument("-o", "--output", help="the new deck, a .pptx")
    ap.add_argument("--list-layouts", action="store_true")
    a = ap.parse_args()

    template = Path(a.template)
    with tempfile.TemporaryDirectory() as scratch:
        prs = _open(template, Path(scratch))
        if a.list_layouts:
            print(f"Layouts in {template.name} (name: placeholders):\n{_layout_list(prs, True)}")
            return
        if not a.spec or not a.output:
            ap.error("give spec.json and -o out.pptx (or --list-layouts)")
        out = Path(a.output)
        if out.suffix.lower() != ".pptx":
            ap.error("-o must end in .pptx")
        if out.resolve() == template.resolve():
            ap.error("write to a new file, not onto the template")
        try:
            spec = json.loads(Path(a.spec).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            sys.exit(f"Error: cannot read {a.spec}: {exc}")
        slides = spec.get("slides") if isinstance(spec, dict) else None
        if not isinstance(slides, list) or not slides:
            sys.exit('Error: the spec needs {"slides": [ {...}, ... ]}')
        dropped = 0 if spec.get("keep_template_slides") else _drop_template_slides(prs)
        names = [_build_slide(prs, s, n) for n, s in enumerate(slides, 1)]
        _add_new_slides_to_sections(prs)
        out.parent.mkdir(parents=True, exist_ok=True)
        prs.save(str(out))
    print(f"Built {len(names)} slide(s) on {template.name} -> {out}")
    if dropped:
        print(f"Dropped the template's {dropped} sample slide(s).")
    for n, name in enumerate(names, 1):
        print(f"  {n}: {name!r}")


if __name__ == "__main__":
    main()
