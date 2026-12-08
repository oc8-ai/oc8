"""JMAP (RFC 8620): the session, method calls, blobs, and the connection test.

Everything goes through one `WebClient` per tool call, poll or check, so the
rules of `webclient.py` hold: https only, every host resolved once and
guarded, credentials only to origins in scope, bounded answers, no secret in
any error.

Where the session comes from (RFC 8620 §2.2):

* The login's JMAP session URL, when one was given; a server address alone
  gets `/.well-known/jmap` added. Otherwise
  `https://<domain of the sender address>/.well-known/jmap`. That origin is
  the client's scope: the person typed it (or the sender address it came
  from).
* The first request goes without credentials. Redirects are followed only
  within that origin (at most `MAX_REDIRECTS`). A redirect to another origin
  is not followed: an unauthenticated answer may not widen where the
  credentials go, so the check stops and names the target, for the person to
  enter as the session URL if they trust it (Fastmail sends fastmail.com to
  api.fastmail.com this way).
* The session is then asked for with credentials (a 401 is the usual first
  answer; Stalwart answers the session right there). Only that
  authenticated answer may name other hosts: its `apiUrl`, `downloadUrl`,
  `uploadUrl` and `eventSourceUrl` must be https and pass the guard, and
  then join the client's scope.

No DNS SRV lookup: the standard library cannot make one, and an explicit
session URL covers what it would find.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, TypeGuard
from urllib.parse import quote, urljoin, urlsplit

from . import dav
from .mailbox import Account, Guard, MailError, time_zone
from .webclient import MAX_REDIRECTS, Response, WebClient, https_url

CORE = "urn:ietf:params:jmap:core"
MAIL = "urn:ietf:params:jmap:mail"
SUBMISSION = "urn:ietf:params:jmap:submission"
CALENDARS = "urn:ietf:params:jmap:calendars"
CONTACTS = "urn:ietf:params:jmap:contacts"
PRINCIPALS = "urn:ietf:params:jmap:principals"
AVAILABILITY = "urn:ietf:params:jmap:principals:availability"

#: The largest JSON answer read (session or method responses).
MAX_JSON_BYTES = 8 * 1024 * 1024
#: Where discovery by domain asks; tests point it at their fake server.
WELL_KNOWN_PORT = 443
WELL_KNOWN_PATH = "/.well-known/jmap"

_JSON = {"Accept": "application/json"}
_REDIRECTS = {301, 302, 303, 307, 308}
#: A JMAP error `type` as we pass it on; anything else is "unknown".
_ERROR_TYPE = re.compile(r"[A-Za-z0-9:._-]{1,100}")
#: A JMAP `Id` (RFC 8620 §1.2): letters, digits, `-` and `_`.
ID = re.compile(r"[A-Za-z0-9_-]{1,255}")
_REQUEST_ERROR = "urn:ietf:params:jmap:error:"
_MIME_TYPE = re.compile(r"[A-Za-z0-9!#$&^_.+-]{1,127}/[A-Za-z0-9!#$&^_.+-]{1,127}")
#: Session limits we use and the RFC's floor when a server leaves one out.
_DEFAULT_LIMITS = {
    "maxCallsInRequest": 16,
    "maxObjectsInGet": 500,
    "maxObjectsInSet": 500,
    "maxSizeUpload": 50_000_000,
    "maxSizeRequest": 10_000_000,
}


#: Method errors that say the server is in trouble, not that the call was
#: wrong (RFC 8620 §3.6.2): worth trying again, like a server not reached.
_SERVER_TROUBLE = {"serverUnavailable", "serverFail", "serverPartialFail"}


class BlobNotFound(MailError):
    """The server answered a download with 404: the blob is gone."""


class MethodError(MailError):
    """A method call the server answered with an error (RFC 8620 §3.6.2):
    `method` and the error's `kind` (its `type`, sanitised), nothing else of
    the server's answer."""

    def __init__(self, method: str, kind: str) -> None:
        reason = "unreachable" if kind in _SERVER_TROUBLE else "invalid"
        super().__init__(f"The JMAP method {method} failed: {kind}.", reason=reason)
        self.method = method
        self.kind = kind


@dataclass(frozen=True)
class Session:
    """The parts of a JMAP session resource this capa uses."""

    api_url: str
    download_url: str
    upload_url: str
    #: Server-level capabilities.
    capabilities: Mapping[str, Any]
    #: accountId -> the account object (`name`, `accountCapabilities`, ...).
    accounts: Mapping[str, Mapping[str, Any]]
    #: capability -> the primary accountId for it.
    primary: Mapping[str, str]
    username: str
    event_source_url: str = ""

    def account_for(self, capability: str) -> str | None:
        """The primary account for `capability`, when the server has one."""
        account = self.primary.get(capability)
        if account and account in self.accounts:
            return account
        return None

    def limit(self, key: str, default: int = 0) -> int:
        """A core limit (`maxObjectsInGet`, `maxCallsInRequest`,
        `maxSizeUpload`, ...): the server's when it gives a positive whole
        number, else `default` (or the RFC's usual value)."""
        core = self.capabilities.get(CORE)
        value = core.get(key) if isinstance(core, Mapping) else None
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
        return default or _DEFAULT_LIMITS.get(key, 1)


# --- the client and the session ----------------------------------------------


def session_url(account: Account) -> str:
    """Where the session is asked for: the login's URL (a bare server
    address gets `/.well-known/jmap`), else the sender's domain."""
    if account.jmap_url:
        url = https_url(account.jmap_url)
        parts = urlsplit(url)
        if parts.path in ("", "/") and not parts.query:
            url = urljoin(url, WELL_KNOWN_PATH)
        return url
    domain = account.from_address.rsplit("@", 1)[-1]
    port = "" if WELL_KNOWN_PORT == 443 else f":{WELL_KNOWN_PORT}"
    try:
        return https_url(f"https://{domain}{port}{WELL_KNOWN_PATH}")
    except MailError:
        raise MailError(
            "The JMAP session cannot be found from the sender address; enter the JMAP session URL."
        ) from None


def client_for(
    account: Account, guard: Guard | None, *, end_time: float | None = None
) -> WebClient:
    """A fresh client for one tool call, poll or check, scoped to the
    session's origin, signing in the way the login says; with `end_time`
    (monotonic), no request of it runs past that moment."""
    bearer = account.password if account.jmap_auth == "bearer" else None
    return WebClient(
        auth=None if bearer else (account.username, account.password),
        bearer=bearer,
        ca_certificate=account.ca_certificate,
        guard=guard,
        secrets=account.secrets,
        scope=session_url(account),
        end_time=end_time,
    )


def discover_session(account: Account, client: WebClient) -> Session:
    """The session resource, read with credentials, its hosts checked and
    added to the client's scope. Raises `MailError`."""
    url = session_url(account)
    auth = False
    hops = 0
    while True:
        response = client.request(
            "GET", url, headers=_JSON, max_bytes=MAX_JSON_BYTES, send_auth=auth
        )
        if response.status in _REDIRECTS:
            hops += 1
            if hops > MAX_REDIRECTS:
                raise MailError("The JMAP server redirected too many times.")
            url = _same_origin_target(client, url, response)
            continue
        if not auth and response.status in (200, 401, 403) and client.allows_credentials_for(url):
            # Asked again with credentials: only an authenticated answer may
            # name the hosts credentials go to, so a session given without
            # them is not used.
            auth = True
            continue
        break
    if response.status in (401, 403):
        raise MailError("The JMAP server rejected the username or password.", reason="auth")
    if response.status == 404:
        raise MailError("No JMAP session was found there; enter the JMAP session URL.")
    if not auth:
        # Not authenticated: anyone on the way may have written the text.
        raise MailError(f"The JMAP session request failed (HTTP {response.status}).")
    if response.status != 200:
        raise client.server_error(response, "The JMAP session request")
    return _session(client, url, response)


def _same_origin_target(client: WebClient, url: str, response: Response) -> str:
    """The target of a redirect from `url`, when it stays on the same origin
    (the client's scope). Another origin is refused and named: the redirect
    was not authenticated, so it may not choose where credentials go."""
    location = response.headers.get("location", "")
    if not location:
        raise MailError("The JMAP server sent a redirect without a target.")
    try:
        target = https_url(location, base=url)
    except MailError:
        raise MailError("The JMAP server redirected to an address that is not https.") from None
    if not client.allows_credentials_for(target):
        shown = client.scrub(target)[:200]
        raise MailError(
            f"The JMAP server sends the session to {shown}. If you trust that address, "
            "enter it as the JMAP session URL."
        )
    return target


def _session(client: WebClient, url: str, response: Response) -> Session:
    data = _json(response, "session")
    if not isinstance(data, dict):
        raise MailError("The JMAP session is not valid.")
    capabilities = data.get("capabilities")
    accounts = data.get("accounts")
    primary = data.get("primaryAccounts")
    if not isinstance(capabilities, dict) or not isinstance(accounts, dict):
        raise MailError("The JMAP session is not valid.")
    if not isinstance(primary, dict):
        primary = {}
    api_url = _session_url(client, url, data.get("apiUrl"), "API", {})
    download_url = _session_url(
        client,
        url,
        data.get("downloadUrl"),
        "download",
        {"accountId": "a", "blobId": "b", "type": "t", "name": "n"},
    )
    upload_url = _session_url(client, url, data.get("uploadUrl"), "upload", {"accountId": "a"})
    event_source_url = ""
    if data.get("eventSourceUrl"):
        event_source_url = _session_url(
            client,
            url,
            data.get("eventSourceUrl"),
            "event source",
            {"types": "t", "closeafter": "no", "ping": "0"},
        )
    # The authenticated session named these hosts: credentials may go there.
    client.extend_scope(
        _expand(u, {"accountId": "a", "blobId": "b", "type": "t", "name": "n"})
        for u in (api_url, download_url, upload_url, event_source_url)
        if u
    )
    username = data.get("username")
    return Session(
        api_url=api_url,
        download_url=download_url,
        upload_url=upload_url,
        capabilities=capabilities,
        accounts={k: v for k, v in accounts.items() if isinstance(k, str) and isinstance(v, dict)},
        primary={k: v for k, v in primary.items() if isinstance(k, str) and isinstance(v, str)},
        username=username if isinstance(username, str) else "",
        event_source_url=event_source_url,
    )


def _session_url(
    client: WebClient, base: str, value: Any, what: str, variables: Mapping[str, str]
) -> str:
    """A URL (or URL template) of the session, resolved against the session
    URL; it must be https and its host reachable from here."""
    if not isinstance(value, str) or not value:
        raise MailError(f"The JMAP session has no {what} address.")
    try:
        resolved = urljoin(https_url(base), value)
        example = https_url(_expand(resolved, variables))
    except (MailError, ValueError):
        raise MailError(f"The JMAP session's {what} address is not https.") from None
    if "{" in urlsplit(resolved).netloc or "}" in urlsplit(resolved).netloc:
        # The host must be fixed: a template may only fill in the path.
        raise MailError(f"The JMAP session's {what} address is not valid.")
    client.vet(example, who=f"The JMAP {what} server")
    return resolved


def _expand(template: str, values: Mapping[str, str]) -> str:
    """`template` (RFC 6570 level 1, as JMAP uses) with `values` filled in,
    each percent-encoded."""
    for name, value in values.items():
        template = template.replace("{" + name + "}", quote(value, safe=""))
    return template


def _json(response: Response, what: str) -> Any:
    try:
        return json.loads(response.body)
    except (ValueError, UnicodeDecodeError):
        raise MailError(f"The JMAP {what} answer is not valid JSON.") from None


# --- method calls -----------------------------------------------------------


def error_type(value: Any) -> str:
    """A server's error type as it may be shown; "unknown" for anything else."""
    return value if isinstance(value, str) and _ERROR_TYPE.fullmatch(value) else "unknown"


def is_id(value: Any) -> TypeGuard[str]:
    """Whether `value` is a JMAP `Id` (`ID`)."""
    return isinstance(value, str) and ID.fullmatch(value) is not None


def _references(arguments: Mapping[str, Any]) -> bool:
    """Whether a call uses the result of an earlier one (`#ids`, ...)."""
    return any(isinstance(key, str) and key.startswith("#") for key in arguments)


def _chunked(session: Session, method: str, arguments: dict[str, Any]) -> list[dict[str, Any]]:
    """`arguments` split so each part stays within the server's object
    limits: the `ids` of a `/get`, the create/update/destroy of a `/set`."""
    if method.endswith("/get") and isinstance(arguments.get("ids"), list):
        size = session.limit("maxObjectsInGet")
        ids = arguments["ids"]
        if len(ids) <= size:
            return [arguments]
        return [{**arguments, "ids": ids[i : i + size]} for i in range(0, len(ids), size)]
    if method.endswith("/set"):
        size = session.limit("maxObjectsInSet")
        items: list[tuple[str, Any]] = []
        for key in ("create", "update"):
            if isinstance(arguments.get(key), dict):
                items += [(key, entry) for entry in arguments[key].items()]
        if isinstance(arguments.get("destroy"), list):
            items += [("destroy", entry) for entry in arguments["destroy"]]
        if len(items) <= size:
            return [arguments]
        parts: list[dict[str, Any]] = []
        for i in range(0, len(items), size):
            part = {k: v for k, v in arguments.items() if k not in ("create", "update", "destroy")}
            for key, entry in items[i : i + size]:
                if key == "destroy":
                    part.setdefault("destroy", []).append(entry)
                else:
                    part.setdefault(key, {})[entry[0]] = entry[1]
            parts.append(part)
        return parts
    return [arguments]


def _merge(parts: list[dict[str, Any]]) -> dict[str, Any]:
    """The answers to the parts of one split call, as one: lists joined,
    objects merged, anything else from the last part."""
    merged: dict[str, Any] = {}
    for part in parts:
        for key, value in part.items():
            if isinstance(value, list) and isinstance(merged.get(key), list):
                merged[key] = [*merged[key], *value]
            elif isinstance(value, dict) and isinstance(merged.get(key), dict):
                merged[key] = {**merged[key], **value}
            else:
                merged[key] = value
    return merged


def call(
    client: WebClient,
    session: Session,
    using: Sequence[str],
    calls: Sequence[tuple[str, dict[str, Any]]],
) -> list[tuple[str, dict[str, Any]]]:
    """Make the method `calls` and return the answers in order, as
    `(name, arguments)`; a method may answer more than once (an implicit
    `Email/set` after `EmailSubmission/set`, for example).

    Call `i` has the call id `c<i>`, which a later call's back-reference
    (`"#ids": {"resultOf": "c0", ...}`) names. Calls are never
    reordered: a back-reference keeps the calls from the one it names to
    itself in one request, and these spans are packed in order into
    requests of at most `maxCallsInRequest` calls and `maxSizeRequest`
    bytes. A span too big for one request is refused. A
    `/get` or `/set` over more objects than
    the server takes at once is split and its answers merged (not for calls
    another refers back to). Any method error is raised as `MailError`
    naming the method and the error type only (`MethodError`)."""
    if not calls:
        return []
    # (call id, method, arguments, original index) per wire call.
    wire: list[tuple[str, str, dict[str, Any], int]] = []
    referenced = {
        ref.get("resultOf")
        for _, arguments in calls
        for key, ref in arguments.items()
        if isinstance(key, str) and key.startswith("#") and isinstance(ref, dict)
    }
    for index, (method, arguments) in enumerate(calls):
        call_id = f"c{index}"
        parts = [arguments] if call_id in referenced else _chunked(session, method, arguments)
        if len(parts) == 1:
            wire.append((call_id, method, parts[0], index))
        else:
            wire += [(f"{call_id}.{n}", method, part, index) for n, part in enumerate(parts)]
    batches = _batches(
        wire, list(using), session.limit("maxCallsInRequest"), session.limit("maxSizeRequest")
    )
    answers: dict[int, list[tuple[str, dict[str, Any]]]] = {}
    for batch in batches:
        names = {call_id: method for call_id, method, _, _ in batch}
        origin = {call_id: index for call_id, _, _, index in batch}
        body = _request_body(list(using), batch)
        response = client.request(
            "POST",
            session.api_url,
            body=body,
            headers={"Content-Type": "application/json", **_JSON},
            max_bytes=MAX_JSON_BYTES,
        )
        for call_id, name, arguments in _responses(client, response):
            if call_id not in names:
                continue
            if name == "error":
                raise MethodError(names[call_id], error_type(arguments.get("type")))
            answers.setdefault(origin[call_id], []).append((name, arguments))
    out: list[tuple[str, dict[str, Any]]] = []
    for index in range(len(calls)):
        got = answers.get(index, [])
        # Answers to the parts of a split call, merged per method name.
        by_name: dict[str, list[dict[str, Any]]] = {}
        for name, arguments in got:
            by_name.setdefault(name, []).append(arguments)
        out += [(name, _merge(parts)) for name, parts in by_name.items()]
    return out


_Wire = tuple[str, str, dict[str, Any], int]


def _request_body(using: list[str], batch: Sequence[_Wire]) -> bytes:
    calls = [[method, args, call_id] for call_id, method, args, _ in batch]
    return json.dumps({"using": using, "methodCalls": calls}).encode()


def _batches(
    wire: Sequence[_Wire], using: list[str], max_calls: int, max_size: int
) -> list[list[_Wire]]:
    """`wire` packed into requests without ever reordering it: the server
    runs a request's calls in order, and `/set` and `/get` calls depend on
    that. A call and the call its back-reference names, with everything
    between them, form a span; overlapping spans merge. Whole spans are
    packed in their order, each request within `max_calls` calls and
    `max_size` bytes; a span too big for one request is refused."""
    position = {call_id: i for i, (call_id, _, _, _) in enumerate(wire)}
    # end[i]: the last call a span starting at call i must reach.
    end = list(range(len(wire)))
    for i, (_, _, arguments, _) in enumerate(wire):
        for key, ref in arguments.items():
            if isinstance(key, str) and key.startswith("#") and isinstance(ref, dict):
                target = position.get(str(ref.get("resultOf")))
                if target is not None:
                    low, high = min(i, target), max(i, target)
                    end[low] = max(end[low], high)
    spans: list[list[_Wire]] = []
    start, reach = 0, 0
    for j in range(len(wire)):
        reach = max(reach, end[j])
        if j == reach:
            spans.append(list(wire[start : j + 1]))
            start, reach = j + 1, j + 1
    batches: list[list[_Wire]] = []
    for span in spans:
        if len(span) > max_calls:
            raise MailError("The JMAP server takes too few method calls at once.")
        if len(_request_body(using, span)) > max_size:
            raise MailError("The JMAP request is larger than the server takes.")
        if batches:
            joined = batches[-1] + span
            if len(joined) <= max_calls and len(_request_body(using, joined)) <= max_size:
                batches[-1] = joined
                continue
        batches.append(span)
    return batches


def _responses(client: WebClient, response: Response) -> list[tuple[str, str, dict[str, Any]]]:
    """`(call id, name, arguments)` of each method response; a request-level
    problem (RFC 8620 §3.6.1) raised with its type."""
    if response.status in (401, 403):
        raise MailError("The JMAP server rejected the username or password.", reason="auth")
    if response.status != 200:
        try:
            problem = json.loads(response.body)
        except (ValueError, UnicodeDecodeError):
            problem = None
        kind = problem.get("type") if isinstance(problem, dict) else None
        if isinstance(kind, str) and kind.startswith(_REQUEST_ERROR):
            raise MailError(f"The JMAP server refused the request: {error_type(kind)}.")
        raise client.server_error(response, "The JMAP request")
    data = _json(response, "method")
    found = data.get("methodResponses") if isinstance(data, dict) else None
    if not isinstance(found, list):
        raise MailError("The JMAP answer has no method responses.")
    out: list[tuple[str, str, dict[str, Any]]] = []
    for item in found:
        if (
            isinstance(item, list)
            and len(item) == 3
            and isinstance(item[0], str)
            and isinstance(item[1], dict)
            and isinstance(item[2], str)
        ):
            out.append((item[2], item[0], item[1]))
    return out


# --- blobs ------------------------------------------------------------------


def download(
    client: WebClient, session: Session, account_id: str, blob_id: str, *, max_bytes: int
) -> bytes:
    """The blob `blob_id`, at most `max_bytes`."""
    url = _expand(
        session.download_url,
        {
            "accountId": account_id,
            "blobId": blob_id,
            "type": "application/octet-stream",
            "name": "blob",
        },
    )
    response = client.request("GET", url, max_bytes=max_bytes, follow=MAX_REDIRECTS)
    if response.status == 404:
        raise BlobNotFound("The JMAP server no longer has this content.")
    if response.status != 200:
        raise client.server_error(response, "The JMAP download")
    return response.body


def upload(
    client: WebClient, session: Session, account_id: str, data: bytes, mime_type: str
) -> str:
    """Upload `data` and return its blobId."""
    if len(data) > session.limit("maxSizeUpload"):
        raise MailError("The file is larger than the JMAP server takes.")
    if not _MIME_TYPE.fullmatch(mime_type):
        mime_type = "application/octet-stream"
    url = _expand(session.upload_url, {"accountId": account_id})
    response = client.request(
        "POST",
        url,
        body=data,
        headers={"Content-Type": mime_type, **_JSON},
        max_bytes=MAX_JSON_BYTES,
    )
    if response.status not in (200, 201):
        raise client.server_error(response, "The JMAP upload")
    answer = _json(response, "upload")
    blob_id = answer.get("blobId") if isinstance(answer, dict) else None
    if not isinstance(blob_id, str) or not blob_id:
        raise MailError("The JMAP upload answer has no blob id.")
    return blob_id


# --- the connection test ----------------------------------------------------


def identity_for(identities: Sequence[Any], address: str) -> str | None:
    """The id of the identity that sends as `address`: one with exactly that
    address, else one for `*@its domain`; None when there is neither."""
    address = address.lower()
    wildcard = "*@" + address.rsplit("@", 1)[-1]
    found: dict[str, str] = {}
    for identity in identities:
        if not isinstance(identity, dict):
            continue
        email, identity_id = identity.get("email"), identity.get("id")
        if isinstance(email, str) and isinstance(identity_id, str) and identity_id:
            found.setdefault(email.strip().lower(), identity_id)
    return found.get(address) or found.get(wildcard)


def _sends_as(identities: Sequence[Any], address: str) -> bool:
    """Whether an identity sends as `address` (or as `*@its domain`)."""
    return identity_for(identities, address) is not None


#: When no identity sends as the sender address (`check` and sending).
NO_IDENTITY = (
    "The JMAP server has no sending identity for the sender address; "
    "add one there or use an address it has."
)


def _account_offers(session: Session, account_id: str, capability: str) -> bool:
    """Whether the account lists `capability` in its `accountCapabilities`."""
    offered = session.accounts.get(account_id, {}).get("accountCapabilities")
    return isinstance(offered, Mapping) and capability in offered


def check(account: Account, *, guard: Guard | None) -> str:
    """Open the session, check it offers mail and sending for the sender
    address, check the CalDAV/CardDAV server when a URL is set
    (`dav.check`), and return a short label for "Save & test", such as
    `JMAP at api.fastmail.com · calendars (JMAP) · contacts (JMAP)`. Sends
    nothing."""
    time_zone(account.time_zone)
    client = client_for(account, guard)
    session = discover_session(account, client)
    needed = {CORE: "core", MAIL: "mail", SUBMISSION: "submission (sending)"}
    missing = [
        name for capability, name in needed.items() if capability not in session.capabilities
    ]
    if missing:
        raise MailError(f"The JMAP server does not offer {', '.join(missing)}.")
    mail_account = session.account_for(MAIL)
    sending_account = session.account_for(SUBMISSION)
    if (
        mail_account is None
        or sending_account is None
        or not _account_offers(session, mail_account, MAIL)
        or not _account_offers(session, sending_account, SUBMISSION)
    ):
        raise MailError("The JMAP login has no mail account it may send from.")
    answers = call(
        client,
        session,
        [CORE, MAIL, SUBMISSION],
        [("Identity/get", {"accountId": sending_account})],
    )
    identities = [
        identity
        for name, args in answers
        if name == "Identity/get" and isinstance(args.get("list"), list)
        for identity in args["list"]
    ]
    if not _sends_as(identities, account.from_address):
        raise MailError(NO_IDENTITY)
    return dav.check_label(
        f"JMAP at {urlsplit(session.api_url).hostname or ''}",
        account,
        guard,
        jmap_calendars=_offers(session, CALENDARS),
        jmap_contacts=_offers(session, CONTACTS),
    )


def _offers(session: Session, capability: str) -> bool:
    """Whether the session's account for `capability` offers it, as the
    calendar and contacts backends require before they use it."""
    account_id = session.account_for(capability)
    if capability not in session.capabilities or account_id is None:
        return False
    offered = session.accounts.get(account_id, {}).get("accountCapabilities")
    return isinstance(offered, Mapping) and isinstance(offered.get(capability), Mapping)
