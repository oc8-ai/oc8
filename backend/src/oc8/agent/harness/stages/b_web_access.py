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

import httpx

if TYPE_CHECKING:
    from oc8.agent.harness.pipeline import GateVerdict

#: The scope a web search is approved under: once per run, any query. Not a
#: host any URL can name (a port is digits), so an approved search never lets
#: a fetch through, nor the other way round.
WEB_SEARCH_SCOPE: Final = "search:web"
#: Key under `run.context` the in-process engine keeps the run's recorded
#: scopes in, so a resumed leg starts with them (the isolated runtime keeps
#: them with the rest of its harness state, `HarnessState.web_scopes`).
RUN_CONTEXT_KEY: Final = "approved_web_scopes"
#: On the run once words from a messenger are in this turn of the web: the scopes above hold
#: only what was approved since. Its value: the approvals given before and not used yet
#: (`control_tools.web_consent_now`).
SINCE_MESSENGER_KEY: Final = "web_scopes_since_messenger"

_FETCH_TOOL: Final = "fetch_url"
_SEARCH_TOOL: Final = "web_search"
#: The tools that reach the web: every call of one goes through the gate,
#: also when its host cannot be told (it is then refused).
WEB_TOOLS: Final = frozenset({_FETCH_TOOL, _SEARCH_TOOL})
#: Why a fetch whose host cannot be told for certain is refused.
UNCLEAR_HOST_REASON: Final = (
    "fetch_url refuses this URL: the host could not be determined unambiguously. "
    "Use a plain http(s) URL."
)
_DEFAULT_PORTS: Final = {"http": 80, "https": 443}
#: How much of a URL or query the approval card shows.
_PREVIEW_CHARS: Final = 300


def normalize_host(url: str) -> str | None:
    """The host a URL reaches, as approvals compare it -- parsed the way the
    fetcher parses it (httpx, which also follows every redirect hop):
    lowercase, IDNA (punycode), no trailing dot, the scheme's default port
    dropped and any other port kept (`example.com:8443`, an IPv6 address in
    brackets).

    None (so the call asks, or a hop is refused) for anything but http(s), a
    URL without a host, one with userinfo or a backslash (`good.com@evil.com`,
    `evil.com\\@good.com`: what a reader sees is not where it goes), and one
    the stdlib parser reads as a different host or port than httpx does."""
    url = url.strip()
    if not url or "\\" in url:
        return None
    try:
        parsed = httpx.URL(url)
        raw = parsed.raw_host.decode("ascii")
        port = parsed.port
    except (httpx.InvalidURL, UnicodeError, ValueError, TypeError):
        return None
    if parsed.scheme.lower() not in _DEFAULT_PORTS or parsed.userinfo:
        return None
    host = raw.lower().rstrip(".")
    if not host:
        return None
    if port == _DEFAULT_PORTS[parsed.scheme.lower()]:
        port = None
    if _stdlib_host(url) != (host, port):
        return None
    shown = f"[{host}]" if ":" in host else host
    return f"{shown}:{port}" if port is not None else shown


def _stdlib_host(url: str) -> tuple[str, int | None] | None:
    """The same URL's (host, non-default port) as the stdlib reads it, for
    `normalize_host`'s cross-check; None when it cannot."""
    try:
        parts = urlsplit(url)
        port = parts.port
        host = (parts.hostname or "").rstrip(".")
        if ":" not in host:
            host = host.encode("idna").decode("ascii")
    except (ValueError, UnicodeError):
        return None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS:
        return None
    if port == _DEFAULT_PORTS[scheme]:
        port = None
    return host.lower(), port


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
    tool: str,
    arguments: Mapping[str, Any],
    *,
    approved: frozenset[str],
    refusal: str | None = None,
) -> GateVerdict | None:
    """Ask when the call reaches a scope this run has not been approved for;
    deny a fetch whose host cannot be told for certain; None (no say) when it
    is approved, the call is not web access, or a fetch names no URL (the
    tool refuses that itself).

    `refusal`: the tool's own refusal of this call, known before it runs
    (`control_tools.web_call_refusal`: the agent's search switch is off, the
    run is restricted, a limit is reached, the Copilot's turn offers no
    fetch). Such a call is denied with that text instead of asked about: a
    card whose approval only leads to the refusal leads nowhere."""
    from oc8.agent.harness.pipeline import GateVerdict

    scope = web_access_scope(tool, arguments)
    if scope is None and tool == _FETCH_TOOL and str(arguments.get("url") or "").strip():
        # A URL whose host cannot be told for certain (not http(s), userinfo,
        # parsers that disagree): never fetched, never asked about.
        return GateVerdict(
            effect="deny",
            rule="web_access",
            reason=UNCLEAR_HOST_REASON,
            tier="write",
        )
    if scope is None or scope in approved:
        return None
    if refusal:
        # The runtimes show a denial as "ERROR: <reason>".
        return GateVerdict(
            effect="deny", rule="web_access", reason=refusal.removeprefix("ERROR: "), tier="read"
        )
    if scope == WEB_SEARCH_SCOPE:
        preview = f"Web search: {_clip(str(arguments.get('query') or ''))}"
    else:
        preview = f"Web access: {scope} — {_clip(str(arguments.get('url') or ''))}"
    # Tier "write": the card is the kind a person may later always allow.
    return GateVerdict(effect="ask", rule="web_access", preview=preview, tier="write", scope=scope)
