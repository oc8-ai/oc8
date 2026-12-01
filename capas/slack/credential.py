"""The connection test for a `slack_bot` login: ask Slack who the token
belongs to, and send nothing.

Runs in the core process. The API work is `mcp_bridge/api.py`, loaded by path
under a name of its own for the reason `events/source.py` gives. Slack's
API host is fixed, so there is no address a person typed to check.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

from oc8.credentials.errors import CredentialCheckFailed

_MODULE = "oc8_capa_slack_api"


def _load_api() -> ModuleType:
    loaded = sys.modules.get(_MODULE)
    if loaded is not None:
        return loaded
    path = Path(__file__).resolve().parent / "mcp_bridge" / "api.py"
    spec = importlib.util.spec_from_file_location(_MODULE, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[_MODULE]
        raise
    return module


async def validate_slack_bot(values: dict[str, str]) -> str:
    """Passes when the token is accepted, and says which bot it is: core
    shows that beside the passed check."""
    api = _load_api()
    try:
        async with api.Client.from_fields(values) as client:
            bot = await api.check_login(client)
            label: str = f"{bot.name} ({bot.team})" if bot.team else bot.name
            return label
    except api.SlackError as exc:
        raise CredentialCheckFailed(str(exc), reason=exc.reason) from None
