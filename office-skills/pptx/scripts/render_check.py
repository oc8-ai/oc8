"""Render a deck and report, as text, the defects a look at the slides would find.

Added for oc8, whose agents cannot view images: the deck is rendered with
LibreOffice, and each rendered word is placed against the shapes of its slide.

Usage:
    python render_check.py deck.pptx

Reports, per slide:
  - text drawn outside every text box, table and chart on the slide (overflow),
  - words of the slide's text that are missing from the render (cut off),
  - shapes that reach past the slide's edge,
  - a page count that differs from the slide count.
Exit 0 when nothing was found, 1 when something was, 2 when it could not check.
"""

import re
import subprocess
import sys
import tempfile
from html import unescape
from pathlib import Path

from office.soffice import run_soffice
from pptx import Presentation
from pptx.util import Emu

EMU_PER_PT = 12700
SLACK_PT = 3.0
_WORD = re.compile(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</word>')
_PAGE = re.compile(r'<page width="([\d.]+)" height="([\d.]+)">(.*?)</page>', re.S)


def _rect(shape):
    if shape.left is None or shape.width is None:
        return None
    return tuple(Emu(v).pt for v in (shape.left, shape.top, shape.left + shape.width, shape.top + shape.height))


def _text_areas(slide):
    areas = []
    for source in (slide.slide_layout.slide_master.shapes, slide.slide_layout.shapes, slide.shapes):
        for shape in source:
            if shape.has_text_frame or shape.shape_type in (6, 3, 19) or getattr(shape, "has_chart", False) \
                    or getattr(shape, "has_table", False):  # 6 group, 3 chart, 19 table
                rect = _rect(shape)
                if rect:
                    areas.append((rect, shape.name))
    return areas


def _inside(box, rect):
    x0, y0, x1, y1 = box
    return x0 >= rect[0] - SLACK_PT and y0 >= rect[1] - SLACK_PT and x1 <= rect[2] + SLACK_PT and y1 <= rect[3] + SLACK_PT


def _words(text):
    return {w for w in re.findall(r"\w{3,}", text.lower())}


def main():
    if len(sys.argv) != 2:
        print(__doc__.strip())
        return 2
    deck = Path(sys.argv[1])
    try:
        prs = Presentation(str(deck))
    except Exception as e:  # noqa: BLE001
        print(f"Error: cannot open {deck}: {e}")
        return 2
    slide_w, slide_h = Emu(prs.slide_width).pt, Emu(prs.slide_height).pt
    problems = []
    with tempfile.TemporaryDirectory() as tmp:
        try:
            run_soffice(["--headless", "--convert-to", "pdf", "--outdir", tmp, str(deck)],
                        capture_output=True, timeout=180)
        except subprocess.TimeoutExpired:
            print(f"Error: LibreOffice did not render {deck} within 180s; could not check")
            return 2
        pdf = Path(tmp) / (deck.stem + ".pdf")
        if not pdf.is_file():
            print(f"Error: LibreOffice did not render {deck}")
            return 2
        try:
            html = subprocess.run(["pdftotext", "-bbox", str(pdf), "-"], capture_output=True,
                                  text=True, check=False, timeout=120).stdout
        except subprocess.TimeoutExpired:
            print(f"Error: pdftotext did not read the render of {deck} within 120s; could not check")
            return 2
    pages = _PAGE.findall(html)
    slides = list(prs.slides)
    if len(pages) != len(slides):
        problems.append(f"deck: {len(slides)} slides but {len(pages)} rendered pages")
    for number, (slide, (page_w, _page_h, body)) in enumerate(zip(slides, pages), start=1):
        scale = slide_w / float(page_w)
        areas = _text_areas(slide)
        drawn, outside = set(), []
        for x0, y0, x1, y1, word in _WORD.findall(body):
            word = unescape(word)
            drawn |= _words(word)
            box = tuple(float(v) * scale for v in (x0, y0, x1, y1))
            if not any(_inside(box, rect) for rect, _ in areas):
                outside.append(word)
        if outside:
            problems.append(f"slide {number}: text outside its box (overflow?): {' '.join(outside)[:200]}")
        expected = set()
        for shape in slide.shapes:
            if shape.has_text_frame:
                expected |= _words(shape.text_frame.text)
            rect = _rect(shape)
            # A shape named decor-bleed-* is meant to run off the slide (a background motif).
            if rect and not shape.name.startswith("decor-bleed") and (rect[0] < -0.5 or rect[1] < -0.5 or rect[2] > slide_w + 0.5 or rect[3] > slide_h + 0.5):
                problems.append(f"slide {number}: shape {shape.name!r} reaches past the slide's edge")
        missing = sorted(expected - drawn)
        if missing:
            problems.append(f"slide {number}: words not in the render (cut off?): {' '.join(missing)[:200]}")
    if problems:
        print(f"FAILED - {len(problems)} problem(s):")
        print("\n".join(f"  {p}" for p in problems))
        return 1
    print(f"PASSED - {len(slides)} slide(s) rendered; no text outside its box, nothing cut off")
    return 0


if __name__ == "__main__":
    sys.exit(main())
