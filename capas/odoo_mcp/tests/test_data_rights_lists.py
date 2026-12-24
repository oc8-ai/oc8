"""Every tool of the bridge, and every argument of one, is sorted into the
data-rights lists of `tool_pack.toml`. What is in none is blocked for people, so
a new one shows here first, and not as a call that stopped working."""

from __future__ import annotations

import sys
import tomllib
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def _evict() -> None:
    """`mcp_bridge` is a package name several capas share (`test_bridge_server`)."""
    for _stale in [n for n in sys.modules if n == "mcp_bridge" or n.startswith("mcp_bridge.")]:
        del sys.modules[_stale]


_evict()
sys.path.insert(0, str(PLUGIN_ROOT))

from mcp_bridge.tools import TOOLS  # noqa: E402

sys.path.remove(str(PLUGIN_ROOT))
_evict()

PACK: dict[str, Any] = tomllib.loads((PLUGIN_ROOT / "tool_pack.toml").read_text())["connections"][0]
ARGUMENTS = {tool.name: list(tool.arguments["properties"]) for tool in TOOLS}
#: Told by the tool alone, whatever it is called with.
WHOLE = [*PACK["metadata_tools"], *PACK["unplaceable_tools"]]


def _lists(tool: str) -> list[str]:
    """Every argument of `tool` the pack sorts, once per list it is in."""
    bulk = PACK["config"]["bulk_tools"].get(tool, {})
    return [
        *PACK["path_arguments"],
        *PACK["value_arguments"],
        *PACK["plain_arguments"],
        *PACK["refused_arguments"].get(tool, []),
        *(bulk[key] for key in ("items", "ids") if key in bulk),
    ]


def test_the_tools_judged_as_a_whole_are_served() -> None:
    assert len(ARGUMENTS) == 16
    assert set(WHOLE) <= set(ARGUMENTS)
    assert len(WHOLE) == len(set(WHOLE))


@pytest.mark.parametrize("tool", [name for name in ARGUMENTS if name not in WHOLE])
def test_every_argument_is_in_exactly_one_list(tool: str) -> None:
    found = Counter(_lists(tool))
    assert {name: found[name] for name in ARGUMENTS[tool]} == dict.fromkeys(ARGUMENTS[tool], 1)


def test_no_tool_takes_a_context() -> None:
    """It switches company, language and archived records."""
    taking = {name for name, arguments in ARGUMENTS.items() if "context" in arguments}
    assert taking and not taking & set(WHOLE)
    assert taking == {t for t, names in PACK["refused_arguments"].items() if "context" in names}
