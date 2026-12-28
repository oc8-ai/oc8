"""What somebody watches is theirs alone. The one way to read it across members
(`db.session.bind_watch_matcher`) is for the matcher of the watches."""

from __future__ import annotations

from pathlib import Path

_SOURCE = Path(__file__).resolve().parents[2] / "src" / "oc8"
#: The function, and the setting itself.
_WAYS = ("bind_watch_matcher", "app.world_watching")
_ALLOWED = ("db/session.py", "world/watch/")


def _users(root: Path) -> set[str]:
    return {
        path.relative_to(root).as_posix()
        for path in root.rglob("*.py")
        if any(way in path.read_text(encoding="utf-8") for way in _WAYS)
    }


def test_only_the_watches_read_across_members() -> None:
    users = _users(_SOURCE)
    assert "db/session.py" in users
    assert {one for one in users if not one.startswith(_ALLOWED)} == set()


def test_the_check_sees_a_stray_use(tmp_path: Path) -> None:
    (tmp_path / "stray.py").write_text("from oc8.db import session\nsession.bind_watch_matcher\n")
    (tmp_path / "raw.py").write_text(
        "text(\"SELECT set_config('app.world_watching', 'on', true)\")"
    )
    assert _users(tmp_path) == {"stray.py", "raw.py"}
