"""Add a text slide to an existing deck in the deck's own design, in one command.

The new slide uses one of the deck's layouts (so fonts, colors and positions match the
slides around it) and fills its title and body placeholders. No unpacking, no XML.

    python append_slide.py deck.pptx -o out.pptx --title "Summary" \\
        --bullet "First point" --bullet "Second point" [--after 3] [--layout "Title and Content"]
    python append_slide.py deck.pptx --list-layouts

Without --layout it takes the layout most of the deck's slides with a title and a body
already use. Without --after the slide goes at the end. The input deck is never changed.
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

from pptx import Presentation
from pptx.enum.shapes import PP_PLACEHOLDER

BODY_TYPES = {PP_PLACEHOLDER.BODY, PP_PLACEHOLDER.OBJECT}
TITLE_TYPES = {PP_PLACEHOLDER.TITLE, PP_PLACEHOLDER.CENTER_TITLE}


def _slots(layout):
    title = body = None
    for ph in layout.placeholders:
        kind = ph.placeholder_format.type
        if kind in TITLE_TYPES and title is None:
            title = ph.placeholder_format.idx
        elif kind in BODY_TYPES and body is None:
            body = ph.placeholder_format.idx
    return title, body


def _layouts(prs):
    return [layout for master in prs.slide_masters for layout in master.slide_layouts]


def _pick_layout(prs, name: str | None):
    layouts = _layouts(prs)
    if name:
        for layout in layouts:
            if layout.name == name:
                return layout
        names = ", ".join(repr(x.name) for x in layouts)
        sys.exit(f"Error: no layout named {name!r}. Layouts in this deck: {names}")
    used = Counter(
        s.slide_layout.name
        for s in prs.slides
        if all(i is not None for i in _slots(s.slide_layout))
    )
    if used:
        best = used.most_common(1)[0][0]
        return next(x for x in layouts if x.name == best)
    for layout in layouts:
        if all(i is not None for i in _slots(layout)):
            return layout
    sys.exit(
        "Error: the deck has no layout with both a title and a body placeholder; pass --layout"
    )


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("deck")
    ap.add_argument(
        "-o", "--output", help="the new deck (required unless --list-layouts)"
    )
    ap.add_argument("--title")
    ap.add_argument(
        "--bullet", action="append", default=[], help="one per point, in order"
    )
    ap.add_argument(
        "--after", type=int, help="slide number to insert after (default: at the end)"
    )
    ap.add_argument("--layout", help="layout name (see --list-layouts)")
    ap.add_argument("--notes", help="speaker notes")
    ap.add_argument("--list-layouts", action="store_true")
    a = ap.parse_args()

    prs = Presentation(a.deck)
    if a.list_layouts:
        used = Counter(s.slide_layout.name for s in prs.slides)
        for layout in _layouts(prs):
            title, body = _slots(layout)
            slots = (
                "+".join(
                    x for x, i in (("title", title), ("body", body)) if i is not None
                )
                or "-"
            )
            print(
                f"{layout.name!r}: {slots}, used by {used.get(layout.name, 0)} slide(s)"
            )
        return
    if not a.output:
        ap.error("-o/--output is required")
    if Path(a.output).resolve() == Path(a.deck).resolve():
        ap.error("write to a new file, not onto the input deck")
    if not a.title and not a.bullet:
        ap.error("give --title and/or --bullet")

    layout = _pick_layout(prs, a.layout)
    title_idx, body_idx = _slots(layout)
    slide = prs.slides.add_slide(layout)
    if a.title:
        if title_idx is None:
            sys.exit(f"Error: layout {layout.name!r} has no title placeholder")
        slide.placeholders[title_idx].text_frame.text = a.title
    if a.bullet:
        if body_idx is None:
            sys.exit(f"Error: layout {layout.name!r} has no body placeholder")
        tf = slide.placeholders[body_idx].text_frame
        tf.text = a.bullet[0]
        for point in a.bullet[1:]:
            tf.add_paragraph().text = point
    # Drop placeholders the layout brought but nothing filled (they show "Click to add …").
    for ph in list(slide.placeholders):
        if not ph.has_text_frame or not ph.text_frame.text.strip():
            ph._element.getparent().remove(ph._element)
    if a.notes:
        slide.notes_slide.notes_text_frame.text = a.notes

    total = len(prs.slides)
    if a.after is not None:
        if not 0 <= a.after < total:
            sys.exit(
                f"Error: --after must be 0-{total - 1} (the deck had {total - 1} slides)"
            )
        ids = prs.slides._sldIdLst
        new = ids[-1]
        ids.remove(new)
        ids.insert(a.after, new)
        position = a.after + 1
    else:
        position = total
    prs.save(a.output)
    print(f"Added slide {position} of {total} ({layout.name!r}) -> {a.output}")


if __name__ == "__main__":
    main()
