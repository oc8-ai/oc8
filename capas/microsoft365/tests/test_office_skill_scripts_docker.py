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


def _template(tmp_path: Path, name: str = "vorlage.potx") -> Path:
    """A company template: own theme colors and fonts, a logo on the master, German layouts."""
    import re

    from pptx import Presentation
    from pptx.oxml.shapes.picture import CT_Picture
    from pptx.util import Inches

    prs = Presentation()
    master = prs.slide_master
    small = _png(tmp_path / "small.png", (40, 40), "#cccccc")
    logo = _png(tmp_path / "logo-src.png", (300, 100), "#c8102e")
    tree = master.shapes._spTree
    for n, (img, x, w, h) in enumerate(((small, 0.2, 0.3, 0.3), (logo, 8.0, 1.5, 0.5)), start=1):
        _, rid = master.part.get_or_add_image_part(str(img))
        pic = CT_Picture.new_pic(
            100 + n, f"Logo {n}", "", rid, Inches(x), Inches(0.2), Inches(w), Inches(h)
        )
        tree.append(pic)
    for layout, german in zip(master.slide_layouts, GERMAN_LAYOUTS, strict=True):
        layout._element.cSld.set("name", german)
    sample = prs.slides.add_slide(master.slide_layouts[1])
    sample.shapes.title.text = "Beispielfolie der Vorlage"
    pptx_path = tmp_path / "built.pptx"
    prs.save(str(pptx_path))

    colors = {
        "dk1": "1A1A1A",
        "lt1": "FFFFFF",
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
                    text = re.sub(
                        rf"<a:{slot}>.*?</a:{slot}>",
                        f'<a:{slot}><a:srgbClr val="{value}"/></a:{slot}>',
                        text,
                        flags=re.S,
                    )
                text = re.sub(r'(<a:majorFont><a:latin typeface=")[^"]*', r"\1Georgia", text)
                text = re.sub(r'(<a:minorFont><a:latin typeface=")[^"]*', r"\1Arial", text)
                data = text.encode()
            if item.filename == "[Content_Types].xml" and name.endswith(".potx"):
                data = data.replace(PRESENTATION_CT.encode(), TEMPLATE_CT.encode())
            dst.writestr(item, data)
    return out


def test_brand_from_template_reads_colors_fonts_and_the_logo(tmp_path: Path) -> None:
    import json

    _template(tmp_path)
    done = _run(
        tmp_path,
        "python /skills/pptx/scripts/brand_from_template.py vorlage.potx --logo-out brand/logo.png",
    )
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
        assert im.size == (300, 100)  # the largest picture, not the small one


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

    _template(tmp_path, "vorlage.pptx")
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


def test_template_deck_takes_a_potx_and_fills_a_picture_placeholder(tmp_path: Path) -> None:
    import json

    _template(tmp_path)
    _png(tmp_path / "foto.png", (800, 600), "#00857c")
    spec = {
        "keep_template_slides": True,
        "slides": [
            {"layout": "Bild mit Überschrift", "title": "Neues Büro", "image": "foto.png"},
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
    assert "2 slide(s) rendered" in done.stdout
    with zipfile.ZipFile(tmp_path / "out.pptx") as z:
        types = z.read("[Content_Types].xml").decode()
        assert PRESENTATION_CT in types and TEMPLATE_CT not in types
        last = z.read("ppt/slides/slide2.xml").decode()
        assert "<p:pic>" in last and 'type="pic"' in last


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
