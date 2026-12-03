"""
Pack an unpacked Office folder into a .docx/.pptx/.xlsx -- or rewrite a packed
file -- without the ZIP folder entries some cloud co-editing services refuse.
Added for oc8, whose runtime has no `zip` command.

Usage:
    python pack.py <unpacked_dir> <out.docx|.pptx|.xlsx>
    python pack.py <packed_file> <out_file>     # same file twice rewrites it in place

[Content_Types].xml goes first. Symbolic links in the folder are skipped (and
named), so nothing outside it is packed; a packed input may contain none.
"""

import os
import sys
import tempfile
import zipfile
from pathlib import Path

from helpers import OOXML_FAMILY, rezip, safe_extract


def _without_links(source: Path, scratch: Path) -> list[str]:
    """Copy `source` into `scratch` leaving out every symbolic link; returns
    the links left out."""
    skipped = []
    for folder, dirs, files in os.walk(source, followlinks=False):
        here = Path(folder)
        for name in list(dirs):
            if (here / name).is_symlink():
                skipped.append((here / name).relative_to(source).as_posix())
                dirs.remove(name)
        for name in files:
            path = here / name
            rel = path.relative_to(source)
            if path.is_symlink():
                skipped.append(rel.as_posix())
                continue
            target = scratch / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(path.read_bytes())
    return skipped


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    source, out = Path(sys.argv[1]), Path(sys.argv[2])
    if out.suffix.lower() not in OOXML_FAMILY:
        print(f"Error: {out} must end in one of: {', '.join(sorted(OOXML_FAMILY))}", file=sys.stderr)
        return 2
    if not out.parent.is_dir():
        print(f"Error: folder {out.parent} does not exist", file=sys.stderr)
        return 2
    if source.is_dir():
        if not (source / "[Content_Types].xml").is_file():
            print(f"Error: {source} has no [Content_Types].xml; is it an unpacked Office file?", file=sys.stderr)
            return 1
        with tempfile.TemporaryDirectory() as scratch:
            skipped = _without_links(source, Path(scratch))
            if skipped:
                print(f"Skipped symbolic link(s), not packed: {', '.join(sorted(skipped))}")
            rezip(Path(scratch), out)
    elif source.is_file() and zipfile.is_zipfile(source):
        with tempfile.TemporaryDirectory() as scratch:
            try:
                with zipfile.ZipFile(source) as zf:
                    safe_extract(zf, Path(scratch))
            except (zipfile.BadZipFile, ValueError, OSError) as e:
                print(f"Error: cannot unpack {source}: {e}", file=sys.stderr)
                return 1
            rezip(Path(scratch), out)
    else:
        print(f"Error: {source} is neither a folder nor an Office file", file=sys.stderr)
        return 2
    print(f"Wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
