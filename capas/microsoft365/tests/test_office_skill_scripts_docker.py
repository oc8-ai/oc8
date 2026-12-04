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
