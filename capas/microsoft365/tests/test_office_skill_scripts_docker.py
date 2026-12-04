"""The pptx skill's add_slide.py, run in the office image the way an agent runs it.

Skipped unless the image is built locally
(`docker build -f backend/Dockerfile.isolated-office -t oc8-agent-isolated-office:dev backend`).
"""

from __future__ import annotations

import subprocess
import zipfile
from pathlib import Path

import pytest

OFFICE_IMAGE = "oc8-agent-isolated-office:dev"
SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "pptx" / "scripts"


def _image_missing() -> str | None:
    try:
        probe = subprocess.run(
            ["docker", "image", "inspect", OFFICE_IMAGE],
            capture_output=True,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"docker is not usable: {exc}"
    return None if probe.returncode == 0 else f"{OFFICE_IMAGE} is not built locally"


_SKIP = _image_missing()
pytestmark = pytest.mark.skipif(_SKIP is not None, reason=_SKIP or "")


def _deck(tmp_path: Path) -> Path:
    from pptx import Presentation

    prs = Presentation()
    for title in ("One", "Two"):
        prs.slides.add_slide(prs.slide_layouts[1]).shapes.title.text = title
    deck = tmp_path / "deck.pptx"
    prs.save(str(deck))
    unpacked = tmp_path / "unpacked"
    with zipfile.ZipFile(deck) as z:
        z.extractall(unpacked)
    for p in [tmp_path, *tmp_path.rglob("*")]:
        p.chmod(0o777 if p.is_dir() else 0o666)
    return unpacked


def _add_slide(tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--user",
            "1000:1000",
            "-v",
            f"{tmp_path}:/workspace/tmp",
            "-v",
            f"{SCRIPTS}:/skills/pptx/scripts:ro",
            "-w",
            "/workspace/tmp",
            "--entrypoint",
            "python",
            OFFICE_IMAGE,
            "/skills/pptx/scripts/add_slide.py",
            *args,
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_a_layout_given_as_a_path_is_taken_by_its_name(tmp_path: Path) -> None:
    unpacked = _deck(tmp_path)
    done = _add_slide(
        tmp_path,
        "unpacked/",
        "ppt/slideLayouts/slideLayout2.xml",
        "--after",
        "ppt/slides/slide2.xml",
    )
    assert done.returncode == 0, done.stderr
    assert "Created ppt/slides/slide3.xml from slideLayout2.xml" in done.stdout
    assert (unpacked / "ppt" / "slides" / "slide3.xml").is_file()


def test_a_slide_that_does_not_exist_names_what_does(tmp_path: Path) -> None:
    _deck(tmp_path)
    done = _add_slide(tmp_path, "unpacked/", "slide9.xml")
    assert done.returncode != 0
    assert "slide1.xml, slide2.xml" in done.stderr
    assert "slideLayout1.xml" in done.stderr


KIT_DECK = (Path(__file__).parent / "fixtures" / "kit_deck.js").read_text()


def _run(tmp_path: Path, command: str) -> subprocess.CompletedProcess[str]:
    for p in [tmp_path, *tmp_path.rglob("*")]:
        p.chmod(0o777 if p.is_dir() else 0o666)
    return subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--user",
            "1000:1000",
            "-v",
            f"{tmp_path}:/workspace/tmp",
            "-v",
            f"{SCRIPTS.parent}:/skills/pptx:ro",
            "-w",
            "/workspace/tmp",
            "--entrypoint",
            "bash",
            OFFICE_IMAGE,
            "-c",
            command,
        ],
        capture_output=True,
        text=True,
        timeout=300,
    )


def test_every_kit_slide_type_builds_a_deck_that_passes_the_checks(
    tmp_path: Path,
) -> None:
    (tmp_path / "make.js").write_text(KIT_DECK)
    done = _run(
        tmp_path,
        "node make.js && python /skills/pptx/scripts/office/validate.py kit.pptx"
        " && python /skills/pptx/scripts/render_check.py kit.pptx",
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "13 slide(s) rendered" in done.stdout


def test_the_kit_refuses_content_that_does_not_fit(tmp_path: Path) -> None:
    (tmp_path / "make.js").write_text(
        'const { createDeck } = require("/skills/pptx/scripts/deck_kit.js");\n'
        'createDeck().stats({ title: "T", stats: [\n'
        '  { value: "x".repeat(30), label: "L" }, { value: "1", label: "L" }] });\n'
    )
    done = _run(tmp_path, "node make.js")
    assert done.returncode != 0
    assert "stats[0].value has 30 characters; at most 10 fit" in done.stderr


def test_append_slide_adds_a_slide_in_the_deck_s_own_layout(tmp_path: Path) -> None:
    from pptx import Presentation

    prs = Presentation()
    for title in ("One", "Two"):
        s = prs.slides.add_slide(prs.slide_layouts[1])
        s.shapes.title.text = title
        s.placeholders[1].text_frame.text = "Body"
    prs.save(str(tmp_path / "in.pptx"))
    done = _run(
        tmp_path,
        'python /skills/pptx/scripts/append_slide.py in.pptx -o out.pptx --title "Summary"'
        ' --bullet "First" --bullet "Second" --after 1'
        " && python /skills/pptx/scripts/slide_text.py out.pptx",
    )
    assert done.returncode == 0, done.stderr
    assert "Added slide 2 of 3 ('Title and Content')" in done.stdout
    order = [line for line in done.stdout.splitlines() if line.startswith("# ")]
    assert order == ["# One", "# Summary", "# Two"]
    assert Presentation(str(tmp_path / "in.pptx")).slides.__len__() == 2


# ---------------------------------------------------------------- company templates

GERMAN_LAYOUTS = (
    "Titelfolie",
    "Titel und Inhalt",
    "Abschnittsüberschrift",
    "Zwei Inhalte",
    "Vergleich",
    "Nur Titel",
    "Leer",
    "Inhalt mit Überschrift",
    "Bild mit Überschrift",
    "Titel und vertikaler Text",
    "Vertikaler Titel und Text",
)
TEMPLATE_CT = "application/vnd.openxmlformats-officedocument.presentationml.template.main+xml"
PRESENTATION_CT = (
    "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"
)


def _png(path: Path, size: tuple[int, int], color: str) -> Path:
    from PIL import Image

    Image.new("RGB", size, color).save(path)
    return path


P14_NS = "http://schemas.microsoft.com/office/powerpoint/2010/main"
SECTIONS = (
    '<p:extLst><p:ext uri="{521415D9-36F7-43E2-AB2F-B90AF26B5E84}">'
    f'<p14:sectionLst xmlns:p14="{P14_NS}">'
    '<p14:section name="Einleitung" id="{6A1B9F43-5A0B-4C38-9F0E-2B7D3C1E4A11}">'
    '<p14:sldIdLst><p14:sldId id="256"/></p14:sldIdLst></p14:section>'
    "</p14:sectionLst></p:ext></p:extLst>"
)
CUSTOM_SHOW = (
    '<p:custShowLst><p:custShow name="Kurz" id="0">'
    '<p:sldLst><p:sld r:id="rId7"/></p:sldLst></p:custShow></p:custShowLst>'
)


def _sha(path: Path) -> str:
    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()


def _template(
    tmp_path: Path,
    name: str = "vorlage.potx",
    *,
    sections: bool = False,
    system_colors: bool = False,
) -> Path:
    """A company template: own theme colors and fonts, a full-slide background picture and
    a logo on the master, German layouts, one sample slide."""
    import re

    from pptx import Presentation
    from pptx.oxml.shapes.picture import CT_Picture
    from pptx.util import Inches

    prs = Presentation()
    master = prs.slide_master
    small = _png(tmp_path / "small.png", (40, 40), "#cccccc")
    logo = _png(tmp_path / "logo-src.png", (300, 100), "#c8102e")
    background = _png(tmp_path / "background.png", (1000, 750), "#f4f4f4")
    tree = master.shapes._spTree
    pictures = (
        (background, 0, 0, 10, 7.5),
        (small, 0.2, 0.2, 0.3, 0.3),
        (logo, 8.0, 0.2, 1.5, 0.5),
    )
    for n, (img, x, y, w, h) in enumerate(pictures, start=1):
        _, rid = master.part.get_or_add_image_part(str(img))
        pic = CT_Picture.new_pic(
            100 + n, f"Bild {n}", "", rid, Inches(x), Inches(y), Inches(w), Inches(h)
        )
        if n == 1:
            tree.insert(2, pic)  # the background goes behind everything
        else:
            tree.append(pic)
    for layout, german in zip(master.slide_layouts, GERMAN_LAYOUTS, strict=True):
        layout._element.cSld.set("name", german)
    sample = prs.slides.add_slide(master.slide_layouts[1])
    sample.shapes.title.text = "Beispielfolie der Vorlage"
    pptx_path = tmp_path / "built.pptx"
    prs.save(str(pptx_path))

    colors = {
        "dk1": '<a:sysClr val="windowText"/>' if system_colors else "1A1A1A",
        "lt1": '<a:sysClr val="window"/>' if system_colors else "FFFFFF",
        "dk2": "002B49",
        "lt2": "EEF1F4",
        "accent1": "C8102E",
        "accent2": "00857C",
        "accent3": "F2A900",
        "accent4": "5B2C83",
    }
    out = tmp_path / name
    with zipfile.ZipFile(pptx_path) as src, zipfile.ZipFile(out, "w") as dst:
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename == "ppt/theme/theme1.xml":
                text = data.decode()
                for slot, value in colors.items():
                    color = value if value.startswith("<") else f'<a:srgbClr val="{value}"/>'
                    text = re.sub(
                        rf"<a:{slot}>.*?</a:{slot}>",
                        f"<a:{slot}>{color}</a:{slot}>",
                        text,
                        flags=re.S,
                    )
                text = re.sub(r'(<a:majorFont><a:latin typeface=")[^"]*', r"\1Georgia", text)
                text = re.sub(r'(<a:minorFont><a:latin typeface=")[^"]*', r"\1Arial", text)
                data = text.encode()
            if item.filename == "ppt/presentation.xml" and sections:
                text = data.decode()
                text = re.sub(r"(<p:notesSz [^>]*/>)", lambda m: m.group(1) + CUSTOM_SHOW, text)
                data = text.replace("</p:presentation>", SECTIONS + "</p:presentation>").encode()
            if item.filename == "[Content_Types].xml" and name.endswith(".potx"):
                data = data.replace(PRESENTATION_CT.encode(), TEMPLATE_CT.encode())
            dst.writestr(item, data)
    return out


def test_brand_from_template_reads_colors_fonts_and_the_logo(tmp_path: Path) -> None:
    import json

    template = _template(tmp_path)
    before = _sha(template)
    done = _run(
        tmp_path,
        "python /skills/pptx/scripts/brand_from_template.py vorlage.potx --logo-out brand/logo.png",
    )
    assert _sha(template) == before
    assert done.returncode == 0, done.stderr
    brand = json.loads(done.stdout)
    theme = brand["theme"]
    assert (theme["primary"], theme["secondary"], theme["tertiary"], theme["quaternary"]) == (
        "C8102E",
        "00857C",
        "F2A900",
        "5B2C83",
    )
    assert (theme["dark"], theme["text"], theme["surface"]) == ("002B49", "1A1A1A", "EEF1F4")
    assert (theme["headFont"], theme["bodyFont"]) == ("Georgia", "Arial")
    assert "Georgia" in brand["fontNote"] and "Arial" not in brand["fontNote"]
    assert brand["logo"] == "brand/logo.png"
    from PIL import Image

    with Image.open(tmp_path / "brand" / "logo.png") as im:
        assert im.size == (300, 100)  # not the full-slide background, not the small one


def test_brand_from_template_reads_system_colors_without_last_color(tmp_path: Path) -> None:
    import json

    _template(tmp_path, system_colors=True)
    done = _run(tmp_path, "python /skills/pptx/scripts/brand_from_template.py vorlage.potx")
    assert done.returncode == 0, done.stderr
    theme = json.loads(done.stdout)["theme"]
    assert theme["text"] == "000000"
    assert theme["dark"] == "002B49"


def test_brand_from_template_without_a_logo_gives_null(tmp_path: Path) -> None:
    import json

    from pptx import Presentation

    Presentation().save(str(tmp_path / "plain.pptx"))
    done = _run(tmp_path, "python /skills/pptx/scripts/brand_from_template.py plain.pptx")
    assert done.returncode == 0, done.stderr
    brand = json.loads(done.stdout)
    assert brand["logo"] is None
    assert brand["theme"]["primary"] and brand["theme"]["headFont"]


def test_template_deck_builds_on_the_template_s_layouts(tmp_path: Path) -> None:
    import json

    from pptx import Presentation

    template = _template(tmp_path, "vorlage.pptx", sections=True)
    before = _sha(template)
    spec = {
        "slides": [
            {"layout": "Titelfolie", "title": "Quartalsbericht", "subtitle": "Q1 2027"},
            {
                "layout": "Titel und Inhalt",
                "title": "Umsatz wuchs um 18 %",
                "bullets": ["Drei neue Regionen", {"text": "Zwei davon profitabel", "level": 1}],
                "notes": "Kurz halten",
            },
            {
                "layout": "Nur Titel",
                "title": "Nach Region",
                "table": {"header": ["Region", "Umsatz"], "rows": [["Nord", "1,2 Mio."]]},
            },
        ]
    }
    (tmp_path / "spec.json").write_text(json.dumps(spec))
    done = _run(
        tmp_path,
        "python /skills/pptx/scripts/template_deck.py vorlage.pptx spec.json -o out.pptx"
        " && python /skills/pptx/scripts/office/validate.py out.pptx"
        " && python /skills/pptx/scripts/render_check.py out.pptx"
        " && python /skills/pptx/scripts/slide_text.py out.pptx",
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "Dropped the template's 1 sample slide(s)." in done.stdout
    assert "3 slide(s) rendered" in done.stdout
    assert "Beispielfolie" not in done.stdout
    deck = Presentation(str(tmp_path / "out.pptx"))
    assert [s.slide_layout.name for s in deck.slides] == list(
        ("Titelfolie", "Titel und Inhalt", "Nur Titel")
    )
    for slide in deck.slides:  # nothing left that would show "Click to add text"
        for ph in slide.placeholders:
            assert not ph.has_text_frame or ph.text_frame.text.strip()
    assert any(shape.has_table for shape in deck.slides[2].shapes)
    assert deck.slides[1].notes_slide.notes_text_frame.text == "Kurz halten"
    with zipfile.ZipFile(tmp_path / "out.pptx") as z:
        assert sum(n.startswith("ppt/slides/slide") for n in z.namelist()) == 3
        pres = z.read("ppt/presentation.xml").decode()
    # The sample slide's section and custom show went with it.
    assert "sectionLst" not in pres and "custShowLst" not in pres
    assert _sha(template) == before


def test_template_deck_takes_a_potx_and_shows_a_placeholder_image_whole(tmp_path: Path) -> None:
    import json
    import re

    from pptx import Presentation

    _template(tmp_path, sections=True)
    _png(tmp_path / "logo-wide.png", (600, 100), "#00857c")
    spec = {
        "keep_template_slides": True,
        "slides": [
            {"layout": "Bild mit Überschrift", "title": "Partner", "image": "logo-wide.png"},
            {
                "layout": "Bild mit Überschrift",
                "title": "Gefüllt",
                "image": "logo-wide.png",
                "image_fit": "fill",
            },
        ],
    }
    (tmp_path / "spec.json").write_text(json.dumps(spec))
    done = _run(
        tmp_path,
        "python /skills/pptx/scripts/template_deck.py vorlage.potx spec.json -o out.pptx"
        " && python /skills/pptx/scripts/office/validate.py out.pptx"
        " && python /skills/pptx/scripts/render_check.py out.pptx",
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "3 slide(s) rendered" in done.stdout
    with zipfile.ZipFile(tmp_path / "out.pptx") as z:
        types = z.read("[Content_Types].xml").decode()
        assert PRESENTATION_CT in types and TEMPLATE_CT not in types
        pres = z.read("ppt/presentation.xml").decode()
    slide_ids = set(re.findall(r'<p:sldId id="(\d+)"', pres))
    section_ids = set(re.findall(r'<p14:sldId id="(\d+)"', pres))
    assert len(slide_ids) == 3 and section_ids == slide_ids  # new slides joined the section

    deck = Presentation(str(tmp_path / "out.pptx"))
    whole, filled = (
        next(s for s in deck.slides[n].shapes if s._element.tag.endswith("}pic")) for n in (1, 2)
    )
    box = deck.slides[1].slide_layout.placeholders[1]
    assert (whole.crop_left, whole.crop_right, whole.crop_top, whole.crop_bottom) == (0, 0, 0, 0)
    assert abs(whole.width / whole.height - 6) < 0.01
    assert whole.width == box.width and whole.height < box.height
    assert whole.top > box.top  # centred in the box
    assert filled.crop_left > 0 and filled.width == box.width and filled.height == box.height


def test_template_deck_refuses_a_table_too_large_for_a_slide(tmp_path: Path) -> None:
    import json

    _template(tmp_path)
    tall = {"header": ["A"], "rows": [[str(i)] for i in range(13)]}
    wide = {"header": [str(i) for i in range(9)], "rows": [["x"] * 9]}
    for n, table in enumerate((tall, wide)):
        spec = {"slides": [{"layout": "Nur Titel", "title": "T", "table": table}]}
        (tmp_path / f"spec{n}.json").write_text(json.dumps(spec))
    done = _run(
        tmp_path,
        "python /skills/pptx/scripts/template_deck.py vorlage.potx spec0.json -o a.pptx;"
        " echo rc=$?;"
        " python /skills/pptx/scripts/template_deck.py vorlage.potx spec1.json -o b.pptx;"
        " echo rc=$?",
    )
    assert done.stdout.split() == ["rc=1", "rc=1"]
    assert "the table has 13 rows; at most 12 fit. Split the table" in done.stderr
    assert "the table has 9 columns; at most 8 fit. Split the table" in done.stderr


def test_template_deck_refuses_a_table_row_that_is_not_a_list(tmp_path: Path) -> None:
    import json

    _template(tmp_path)
    table = {"header": ["Region", "Umsatz"], "rows": [["Nord", "1"], "Süd, 2"]}
    spec = {"slides": [{"layout": "Nur Titel", "title": "T", "table": table}]}
    (tmp_path / "spec.json").write_text(json.dumps(spec))
    done = _run(
        tmp_path,
        "python /skills/pptx/scripts/template_deck.py vorlage.potx spec.json -o out.pptx",
    )
    assert done.returncode == 1
    assert "table row 2 must be a list of cells" in done.stderr
    assert "Traceback" not in done.stderr
    assert not (tmp_path / "out.pptx").exists()


def test_template_deck_names_the_layouts_when_one_does_not_exist(tmp_path: Path) -> None:
    import json

    _template(tmp_path)
    (tmp_path / "spec.json").write_text(
        json.dumps({"slides": [{"layout": "Title Slide", "title": "X"}]})
    )
    done = _run(
        tmp_path,
        "python /skills/pptx/scripts/template_deck.py vorlage.potx spec.json -o out.pptx",
    )
    assert done.returncode != 0
    assert "no layout named 'Title Slide'" in done.stderr
    assert "'Titelfolie': title+subtitle" in done.stderr
    assert "'Bild mit Überschrift'" in done.stderr
    assert not (tmp_path / "out.pptx").exists()
    listed = _run(
        tmp_path, "python /skills/pptx/scripts/template_deck.py vorlage.potx --list-layouts"
    )
    assert listed.returncode == 0, listed.stderr
    assert "'Titel und Inhalt': title+body (used by slide 1)" in listed.stdout
