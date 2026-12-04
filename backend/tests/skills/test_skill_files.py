"""oc8.skills.files: the one reader of a skill's own files, for both shapes
of `reference_root` -- a capa skill on disk (`<capa>/<subpath>`) and an
imported one in the database (`imported:<skill_version_id>`). Only what is
under references/, assets/ and scripts/ is ever served."""

from __future__ import annotations

import types
import uuid
from pathlib import Path
from typing import Any

import pytest

# skills.runtime only imports once the agent package has (a cycle older
# than this module); importing it first keeps this file runnable on its own.
import oc8.agent  # noqa: F401
from oc8 import models as m
from oc8.skills.files import (
    SkillFileError,
    read_skill_file,
    skill_dir_name,
    skill_files,
)
from oc8.skills.runtime import LoadedSkill, instruction_block
from oc8.skills.schema import parse_definition
from tests.conftest import AppSessionFactory


def _skill(name: str, *, reference_root: str | None) -> LoadedSkill:
    definition: dict[str, Any] = {
        "oc8_skill": 1,
        "id": "sk-x",
        "version": "1.0.0",
        "instruction": "Do the thing.",
        "requires": {"tools": [], "kbs": []},
        "guardrails": [],
        "reference_root": reference_root,
    }
    return LoadedSkill(
        skill_id=uuid.uuid4(),
        skill_version_id=uuid.uuid4(),
        name=name,
        description="d",
        tool_name="skill_x",
        definition=parse_definition(definition),
        creator_id=None,
    )


def _capa(tmp_path: Path) -> Path:
    folder = tmp_path / "docs_capa"
    skill = folder / "skills" / "slides"
    (skill / "scripts").mkdir(parents=True)
    (skill / "references").mkdir()
    (skill / "SKILL.md").write_text("# Slides\n")
    (skill / "secret.toml").write_text("key = 'x'\n")
    (skill / "scripts" / "a.py").write_text("print('hi')\n")
    (skill / "references" / "r.md").write_text("read me\n")
    return folder


def _find(folder: Path) -> Any:
    plugin = types.SimpleNamespace(valid=True, path=str(folder))
    return lambda name: plugin


@pytest.mark.asyncio
async def test_skill_files_returns_only_the_three_subdirs(tmp_path: Path) -> None:
    folder = _capa(tmp_path)
    skill = _skill("Slides", reference_root="docs_capa/skills/slides")

    files = await skill_files(None, tenant_id=uuid.uuid4(), skill=skill, find=_find(folder))

    assert files == {"scripts/a.py": b"print('hi')\n", "references/r.md": b"read me\n"}


@pytest.mark.asyncio
async def test_skill_files_never_follows_a_link_out_of_the_skill(tmp_path: Path) -> None:
    folder = _capa(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("not yours")
    (folder / "skills" / "slides" / "references" / "leak.md").symlink_to(outside)
    skill = _skill("Slides", reference_root="docs_capa/skills/slides")

    files = await skill_files(None, tenant_id=uuid.uuid4(), skill=skill, find=_find(folder))

    assert "references/leak.md" not in files


@pytest.mark.asyncio
async def test_skill_files_reads_imported_skills_from_the_db(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    version_id = uuid.uuid4()
    async with app_session(tenant) as db:
        for rel, content in (
            ("scripts/build.py", b"print(1)\n"),
            ("references/how.md", b"how\n"),
        ):
            db.add(
                m.ImportedSkillFile(
                    tenant_id=tenant, skill_version_id=version_id, rel_path=rel, content=content
                )
            )
        # Another version's file is not this skill's.
        db.add(
            m.ImportedSkillFile(
                tenant_id=tenant,
                skill_version_id=uuid.uuid4(),
                rel_path="scripts/other.py",
                content=b"x",
            )
        )
        await db.flush()
        skill = _skill("Sheet Builder", reference_root=f"imported:{version_id}")

        files = await skill_files(db, tenant_id=tenant, skill=skill)
        one = await read_skill_file(db, tenant_id=tenant, skill=skill, rel_path="scripts/build.py")

    assert files == {"scripts/build.py": b"print(1)\n", "references/how.md": b"how\n"}
    assert one == b"print(1)\n"


@pytest.mark.asyncio
async def test_read_skill_file_keeps_todays_error_texts(tmp_path: Path) -> None:
    folder = _capa(tmp_path)
    skill = _skill("Slides", reference_root="docs_capa/skills/slides")
    tenant = uuid.uuid4()

    with pytest.raises(SkillFileError, match="must start with references/"):
        await read_skill_file(
            None, tenant_id=tenant, skill=skill, rel_path="secret.toml", find=_find(folder)
        )
    with pytest.raises(SkillFileError, match=r"no such file: scripts/nope\.py"):
        await read_skill_file(
            None, tenant_id=tenant, skill=skill, rel_path="scripts/nope.py", find=_find(folder)
        )
    with pytest.raises(SkillFileError, match="has no reference files"):
        await read_skill_file(
            None, tenant_id=tenant, skill=_skill("Bare", reference_root=None), rel_path="x"
        )


def test_skill_dir_name() -> None:
    assert skill_dir_name(_skill("X", reference_root="docs_capa/skills/slides")) == "slides"
    imported = _skill("Sheet Builder!", reference_root=f"imported:{uuid.uuid4()}")
    assert skill_dir_name(imported) == "sheet_builder"


def test_instruction_block_names_the_files_path() -> None:
    skill = _skill("Slides", reference_root="docs_capa/skills/slides")

    block = instruction_block(skill, files_path="/skills/slides")

    assert "This skill's files are in `/skills/slides`: run its scripts from there." in block
    assert "`/workspace/input/`" in block and "`/workspace/output/`" in block
    assert "/skills" not in instruction_block(skill)


def test_instruction_block_points_moved_files_at_their_folder() -> None:
    """Seeded at /skills/slides_2 (another skill took /skills/slides): the
    procedure's paths follow, whole segments only, and the note says where
    the skill's reference files' own paths now point."""
    from dataclasses import replace

    base = _skill("Slides", reference_root="docs_capa/skills/slides")
    skill = replace(
        base,
        definition=replace(
            base.definition,
            instruction=(
                "Run /skills/slides/scripts/a.py, read `/skills/slides/references/r.md`, "
                "see /skills/slides. Not /skills/slides_tools/x.py."
            ),
        ),
    )

    moved = instruction_block(skill, files_path="/skills/slides_2")
    assert "Run /skills/slides_2/scripts/a.py" in moved
    assert "`/skills/slides_2/references/r.md`" in moved
    assert "see /skills/slides_2." in moved
    assert "/skills/slides_tools/x.py" in moved
    assert "say `/skills/slides/`, use `/skills/slides_2/` instead." in moved

    # In its own folder, or with no files seeded: the text is unchanged.
    home = instruction_block(skill, files_path="/skills/slides")
    assert "Run /skills/slides/scripts/a.py" in home and "instead" not in home
    assert "Run /skills/slides/scripts/a.py" in instruction_block(skill)


def _root_capa(tmp_path: Path) -> Path:
    """A capa that IS the skill (reference_root="capa"): its manifest and
    setup sit right beside the skill's own subdirectories."""
    folder = tmp_path / "capa"
    (folder / "scripts").mkdir(parents=True)
    (folder / "setup").mkdir()
    (folder / "plugin.toml").write_text("secret = 'x'\n")
    (folder / "setup" / "form.toml").write_text("form\n")
    (folder / "scripts" / "ok.py").write_text("ok\n")
    return folder


@pytest.mark.asyncio
async def test_a_link_out_of_its_subdir_is_neither_seeded_nor_served(tmp_path: Path) -> None:
    folder = _root_capa(tmp_path)
    (folder / "scripts" / "p.toml").symlink_to(Path("..") / "plugin.toml")
    skill = _skill("Root", reference_root="capa")
    tenant = uuid.uuid4()

    files = await skill_files(None, tenant_id=tenant, skill=skill, find=_find(folder))

    assert files == {"scripts/ok.py": b"ok\n"}
    with pytest.raises(SkillFileError):
        await read_skill_file(
            None, tenant_id=tenant, skill=skill, rel_path="scripts/p.toml", find=_find(folder)
        )


@pytest.mark.asyncio
async def test_a_subdir_that_links_to_the_skill_folder_gives_nothing(tmp_path: Path) -> None:
    folder = _root_capa(tmp_path)
    (folder / "assets").symlink_to(Path("."))
    skill = _skill("Root", reference_root="capa")
    tenant = uuid.uuid4()

    files = await skill_files(None, tenant_id=tenant, skill=skill, find=_find(folder))

    assert files == {"scripts/ok.py": b"ok\n"}
    for rel in ("assets/plugin.toml", "assets/setup/form.toml", "assets/scripts/ok.py"):
        with pytest.raises(SkillFileError):
            await read_skill_file(
                None, tenant_id=tenant, skill=skill, rel_path=rel, find=_find(folder)
            )


@pytest.mark.parametrize("root", ["capa/.", "capa/..", "capa/", "capa/skills/.."])
def test_skill_dir_name_falls_back_to_the_name_for_a_dotted_root(root: str) -> None:
    assert skill_dir_name(_skill("Sheet Builder", reference_root=root)) == "sheet_builder"
