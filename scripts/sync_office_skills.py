#!/usr/bin/env python3
"""Copy the shared office document skills into the capas that ship them.

The source lives in ``office-skills/<slug>/`` at the repository root, outside
every capa discovery root (a folder with a root SKILL.md would otherwise be
discovered as a capa of its own). This script writes
``capas/<capa>/skills/<slug>/`` for every capa in ``CAPAS``, replacing the one
per-capa values in each SKILL.md (``{{REQUIRES_TOOL}}``, the capa's tool-pack
connection, and ``{{CAPA_LABEL}}``, its display label -- a skill is found by its
name, so two capas shipping one name would collide), and removes files the
source no longer has. File contents and the executable bit must match.

Only the shared slugs (``SLUGS``) are compared, written and cleaned: a capa's
own skill folders beside them (``capas/<capa>/skills/<other>/``) are its own
and never reported as stale.

    python scripts/sync_office_skills.py           # write the copies
    python scripts/sync_office_skills.py --check   # list differences, exit 1 if any
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

#: capa -> the values its SKILL.md files get for each placeholder.
CAPAS = {
    "microsoft365": {"{{REQUIRES_TOOL}}": "microsoft365", "{{CAPA_LABEL}}": "Microsoft 365"},
    "google_workspace": {
        "{{REQUIRES_TOOL}}": "google_workspace",
        "{{CAPA_LABEL}}": "Google Workspace",
    },
}
SLUGS = ("docx", "pptx", "xlsx", "pdf")
_IGNORED = {"__pycache__", ".DS_Store"}


def _source_files(skill_dir: Path) -> dict[str, Path]:
    return {
        path.relative_to(skill_dir).as_posix(): path
        for path in sorted(skill_dir.rglob("*"))
        if path.is_file() and not _IGNORED & set(path.relative_to(skill_dir).parts)
    }


def _executable(path: Path) -> bool:
    """The one mode bit git keeps."""
    return bool(path.stat().st_mode & 0o111)


def _content(path: Path, rel: str, values: dict[str, str]) -> bytes:
    data = path.read_bytes()
    if rel == "SKILL.md":
        for placeholder, value in values.items():
            data = data.replace(placeholder.encode(), value.encode())
    return data


def _expected(source: Path, values: dict[str, str]) -> dict[str, tuple[bytes, Path]]:
    """``<slug>/<path>`` -> (bytes, source file) for one capa."""
    out: dict[str, tuple[bytes, Path]] = {}
    for slug in SLUGS:
        files = _source_files(source / slug)
        if "SKILL.md" not in files:
            raise SystemExit(f"{source / slug}: no SKILL.md")
        for rel, path in files.items():
            out[f"{slug}/{rel}"] = (_content(path, rel, values), path)
    return out


def _present(skills_dir: Path) -> set[str]:
    found: set[str] = set()
    for slug in SLUGS:
        found |= {f"{slug}/{rel}" for rel in _source_files(skills_dir / slug)}
    return found


def sync(repo_root: Path, *, check: bool) -> list[str]:
    """Write (or with ``check`` only compare) every capa's copy; returns the
    repository-relative paths that differ(ed)."""
    source = repo_root / "office-skills"
    differences: list[str] = []
    for capa, values in CAPAS.items():
        skills_dir = repo_root / "capas" / capa / "skills"
        expected = _expected(source, values)
        for rel, (data, origin) in expected.items():
            target = skills_dir / rel
            if (
                target.is_file()
                and target.read_bytes() == data
                and _executable(target) == _executable(origin)
            ):
                continue
            differences.append(f"capas/{capa}/skills/{rel}")
            if not check:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                shutil.copymode(origin, target)
        for rel in sorted(_present(skills_dir) - set(expected)):
            differences.append(f"capas/{capa}/skills/{rel}")
            if not check:
                (skills_dir / rel).unlink()
        if not check:
            for slug in SLUGS:
                for folder in sorted((skills_dir / slug).rglob("*"), reverse=True):
                    if folder.is_dir() and not any(folder.iterdir()):
                        folder.rmdir()
    return differences


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="compare only; exit 1 on drift")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args(argv)
    differences = sync(args.repo_root, check=args.check)
    if args.check:
        if differences:
            print("Out of date with office-skills/ (run scripts/sync_office_skills.py):")
            print("\n".join(f"  {path}" for path in differences))
            return 1
        print("All office skill copies match office-skills/.")
        return 0
    print(f"Wrote {len(differences)} file(s)." if differences else "Nothing to change.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
