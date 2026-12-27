"""No engine tells what a statement was given: an error's text goes to the log and the
traces, and a search word or a mail's subject would go with it."""

from __future__ import annotations

import ast
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from oc8.db import engine as engines
from oc8.db.session import tenant_session

BACKEND = Path(__file__).resolve().parents[2]
_MAKES = {"create_async_engine", "create_engine", "engine_from_config"}


def test_every_engine_hides_its_parameters() -> None:
    found = []
    for path in [*(BACKEND / "src").rglob("*.py"), BACKEND / "migrations" / "env.py"]:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) in _MAKES:
                hides = [one.value for one in node.keywords if one.arg == "hide_parameters"]
                assert [getattr(one, "value", None) for one in hides] == [True], path
                found.append(path.name)
    assert sorted(found) == ["__init__.py", "engine.py", "env.py", "session.py"]


@pytest.mark.asyncio
async def test_an_error_does_not_tell_what_was_searched_for() -> None:
    async with tenant_session(uuid.uuid4()) as db:
        with pytest.raises(DBAPIError) as failed:
            await db.execute(text("SELECT CAST(:q AS text)"), {"q": "divorce\0"})
        await db.rollback()
    assert "divorce" not in str(failed.value) and "SELECT CAST" in str(failed.value)
    assert engines.get_engine().sync_engine.hide_parameters
