"""B -- web access asks per host.

An agent reaches the internet only after a person said yes: the first
`fetch_url` to a host, and the first `web_search` of a run, ask -- for every
agent, whatever its autonomy. Once approved (and run), the scope is recorded
on the run's harness state (`HarnessState.web_scopes`) and later calls to it
pass. A host is exact: an approved `example.com` does not cover
`sub.example.com`.

Pure functions only; `Harness.gate` asks `web_access_verdict` before the
posture check, and the runtimes call `Harness.note_web_access` after a call
ran.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from oc8.agent.harness.pipeline import GateVerdict

#: The scope a web search is approved under: once per run, any query.
WEB_SEARCH_SCOPE: Final = "web_search"
#: Key under `run.context` the in-process engine keeps the run's recorded
#: scopes in, so a resumed leg starts with them (the isolated runtime keeps
#: them with the rest of its harness state, `HarnessState.web_scopes`).
RUN_CONTEXT_KEY: Final = "approved_web_scopes"

_FETCH_TOOL: Final = "fetch_url"
_SEARCH_TOOL: Final = "web_search"
_DEFAULT_PORTS: Final = {"http": 80, "https": 443}
#: How much of a URL or query the approval card shows.
_PREVIEW_CHARS: Final = 300


def normalize_host(url: str) -> str | None:
    """The host a URL reaches, as approvals compare it: lowercase, IDNA
    (punycode), no trailing dot, the scheme's default port dropped and any
    other port kept (`example.com:8443`). None for anything but http(s) or a
    URL without a host."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS:
        return None
    host = (parts.hostname or "").rstrip(".")
    if not host:
        return None
    try:
        host = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None
    if port is not None and port != _DEFAULT_PORTS[scheme]:
        return f"{host}:{port}"
    return host


def web_access_scope(tool: str, arguments: Mapping[str, Any]) -> str | None:
    """What a call reaches on the web: the host for `fetch_url`,
    `WEB_SEARCH_SCOPE` for `web_search`, None for any other tool (and for a
    fetch without a usable http(s) URL, which the tool itself refuses)."""
    if tool == _FETCH_TOOL:
        return normalize_host(str(arguments.get("url") or ""))
    if tool == _SEARCH_TOOL:
        return WEB_SEARCH_SCOPE
    return None


def _clip(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= _PREVIEW_CHARS else text[: _PREVIEW_CHARS - 1] + "…"


def web_access_verdict(
    tool: str, arguments: Mapping[str, Any], *, approved: frozenset[str]
) -> GateVerdict | None:
    """Ask when the call reaches a scope this run has not been approved for;
    None (no say) when it is approved or the call is not web access."""
    from oc8.agent.harness.pipeline import GateVerdict

    scope = web_access_scope(tool, arguments)
    if scope is None or scope in approved:
        return None
    if scope == WEB_SEARCH_SCOPE:
        preview = f"Web search: {_clip(str(arguments.get('query') or ''))}"
    else:
        preview = f"Web access: {scope} — {_clip(str(arguments.get('url') or ''))}"
    # Tier "write": the card is the kind a person may later always allow.
    return GateVerdict(effect="ask", rule="web_access", preview=preview, tier="write", scope=scope)
