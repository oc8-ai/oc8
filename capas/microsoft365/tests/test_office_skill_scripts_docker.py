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
            ["docker", "image", "inspect", OFFICE_IMAGE], capture_output=True, timeout=20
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
            "docker", "run", "--rm", "--network", "none", "--user", "1000:1000",
            "-v", f"{tmp_path}:/workspace/tmp", "-v", f"{SCRIPTS}:/skills/pptx/scripts:ro",
            "-w", "/workspace/tmp", "--entrypoint", "python", OFFICE_IMAGE,
            "/skills/pptx/scripts/add_slide.py", *args,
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
