"""The connector seam: what core is allowed to know about a source.

Core learns a `frozenset[str]` of URIs and one `Attestation` member. It never
reads a connector's vendor config -- `maxFiles`, a bucket, a folder id -- because
the moment it does, the registry's software-neutrality rule is gone and every
new connector needs a core change to be reconcilable.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal, Protocol, runtime_checkable


class ConnectorError(Exception):
    """Raised for unknown connector type, invalid config, or a blocked fetch."""


@dataclass(frozen=True)
class DocumentAccess:
    """Who the source lets read one document, as opaque strings core only compares.

    `complete` says `principals` is the whole list. A connector that could not
    read all of it says so rather than handing over a partial one: an incomplete
    list grants nothing.
    """

    principals: frozenset[str]
    complete: bool


@dataclass
class RawDocument:
    source_uri: str
    title: str
    content: str
    content_type: str
    content_hash: str
    metadata: dict[str, Any] = field(default_factory=dict)
    access: DocumentAccess | None = None


@dataclass(frozen=True)
class SourceChange:
    """One thing that changed at the source since the last sync token.

    `content`: the document is new or edited; `document` carries it, `access`
    included, and core re-ingests it. Or, instead of `document`, `content_hash`
    names the version and `load` reads it: core calls `load` only for a version
    it will ingest -- not one the base already holds with that hash, not one
    past `content_limit` -- so an unchanged or deferred document is never
    downloaded, nor its access read (the access sweep reads that). `access`:
    only who may read it changed;
    core rewrites the stored list (`access=None` stores it hidden, never open).
    `deleted`: the document is gone; core tombstones it as an absence.

    A list never widens access to content it was not read for. For `access`,
    set `content_hash` to the version the list was read with; a base holding
    another version (or any base, without the hash) only narrows to it.
    """

    kind: Literal["content", "access", "deleted"]
    source_uri: str
    document: RawDocument | None = None
    access: DocumentAccess | None = None
    #: For `access`: the content version (`RawDocument.content_hash`) the list
    #: belongs to. A connector should supply it: only a base holding exactly
    #: that version takes the list in full, and without it every base narrows.
    #: For a `content` change with `load`: the version `load` will return.
    content_hash: str | None = None
    #: For `content`, in place of `document`: reads the document, its access
    #: included. Called at most once, while the stream is suspended at this
    #: change. None from it: the document is not ingested after all.
    load: Callable[[], Awaitable[RawDocument | None]] | None = None


@dataclass(frozen=True)
class SyncToken:
    """Where the next change stream continues from. The last item a stream yields.

    Opaque to core: it stores `value` per knowledge base and hands it back as
    `cursor["sync"]`, but only after a pass that delivered every change.
    """

    value: dict[str, Any]


class ResyncRequired(Exception):
    """The source cannot continue from the stored sync token (expired, reset).

    Core drops the token and runs a full `fetch` pass, with `attest_listing`,
    instead. The next stream then starts with no token.
    """


@dataclass
class ValidationResult:
    ok: bool
    error: str | None = None


@dataclass
class SourceItemMeta:
    uri: str
    title: str


class Attestation(StrEnum):
    """How much a connector is willing to swear about a listing it just made.

    These three are core's entire vocabulary for "what does this source hold",
    and the conclusions core may draw from each are written down in exactly one
    place, `reconcile.py`'s module docstring.
    """

    # This URI set is EVERYTHING the source now holds, enumerated to the end of
    # its pagination. Absence from it is evidence -- the only member that is.
    AUTHORITATIVE = "authoritative"
    # Cannot enumerate everything; the named URIs are gone. Absence from a
    # REMOVALS listing means nothing, and it can never forgive a document it
    # does not mention, because it never claimed to see one.
    REMOVALS = "removals"
    # Conclude nothing. An API error, a timeout, and a connector with no
    # `attest_listing` at all collapse to this.
    NONE = "none"


@dataclass(frozen=True)
class SourceListing:
    """A connector's answer to "what do you hold right now".

    Frozen because core passes it into the one function that may delete on the
    strength of it; a listing that could be edited between the refusals and the
    diff would make those refusals advisory.

    `reason` carries the downgrade in words. A `NONE` an operator cannot explain
    reads as a bug in the sweep, and they go looking in the wrong place.
    """

    attestation: Attestation
    present_uris: frozenset[str] = frozenset()  # meaningful only for AUTHORITATIVE
    removed_uris: frozenset[str] = frozenset()  # meaningful only for REMOVALS
    reason: str | None = None


@runtime_checkable
class AuthContext(Protocol):
    """What a connector uses to authenticate.

    `token()` hands out an OAuth access token that is always fresh -- refresh is
    invisible to connectors. `token(scope=...)` asks for one of another resource
    than the connection's default; a connection that cannot mint it raises.
    `secret(ref)` reaches a non-OAuth credential (an S3 access key, say) from
    the tenant's secret store BY REFERENCE, so the source config carries the
    reference and never the value.
    """

    async def token(self, scope: str | None = None) -> str: ...
    async def secret(self, ref: str) -> str: ...
    async def credential(self, credential_id: str, field_key: str) -> str: ...


@runtime_checkable
class Connector(Protocol):
    """What every source connector must answer.

    `attest_listing` (see `AttestingConnector`) is deliberately NOT on this list.
    It is optional, resolved by `getattr`, and a connector that never grows one
    keeps working and means `Attestation.NONE`.

    The `cursor` handed to `fetch` is **core-owned**. `ingest.py` is its only
    writer in the repo, and this slice makes that ownership explicit rather than
    a coincidence: `cursor["hashes"]` is a core-maintained set of content digests
    a connector MAY consult to skip unchanged documents, and core may REMOVE
    entries from it -- it does, when a document that vanished upstream is
    reduced, so that the same document can be ingested again if it comes back.
    A connector must therefore treat a missing digest as "fetch it", never as
    "this cannot have been seen before".
    """

    type_id: str
    # Presentation is declared by the connector itself.  The core only renders
    # this metadata; it must not keep a catalogue of vendor-specific sources.
    label: str
    description: str
    config_schema: dict[str, Any]
    # Provider id when the connector needs an oauth_connection, else None.
    requires_oauth: str | None

    async def validate(
        self, config: dict[str, Any], auth: AuthContext | None = None
    ) -> ValidationResult: ...
    async def discover(
        self, config: dict[str, Any], auth: AuthContext | None = None
    ) -> list[SourceItemMeta]: ...
    def fetch(
        self,
        config: dict[str, Any],
        cursor: dict[str, Any] | None,
        auth: AuthContext | None = None,
    ) -> AsyncIterator[RawDocument]: ...


class AttestingConnector(Protocol):
    """The OPTIONAL half of the seam: a connector willing to say what it holds.

    Core resolves this with `getattr(connector, "attest_listing", None)` and
    never `isinstance`, exactly as `evidence/sweep.py` resolves the optional
    evidence half of the runtime seam, and for the identical reason: a plugin
    loaded from outside this package only has to answer the name, not import
    core's type to prove it. It is a separate Protocol rather than a member of
    `Connector` so that the four shipped connectors stay structurally valid
    `Connector`s without growing a method they cannot honestly implement --
    declaring it on `Connector` would make the optional thing mandatory. It is
    NOT `@runtime_checkable`, so an `isinstance` against it raises at import of
    the first call rather than quietly answering a question it cannot answer:
    a class can satisfy the name and still be lying, which is why the refusals
    in `reconcile.py` exist.

    `discover()` is not this method and must never be used as one. `discover()`
    answers a PREVIEW question and is allowed to be a sample -- `website.py`
    returns exactly one item, the start URL -- so attaching a completeness claim
    to it would make every preview call a deletion authority.

    An implementation raises rather than attesting an empty set when the API
    refuses it: a revoked grant answering `AUTHORITATIVE` with no URIs is the
    wire shape of "the customer deleted everything".
    """

    async def attest_listing(
        self, config: dict[str, Any], auth: AuthContext | None = None
    ) -> SourceListing: ...


class ChangeStreamConnector(Protocol):
    """The OPTIONAL change-stream half of the seam, resolved by `getattr` like
    `attest_listing`. A connector with `changes` is synced by what changed
    instead of by a full `fetch`.

    `changes` yields `SourceChange`s and ends with one `SyncToken`. The `cursor`
    it gets is the source cursor with `cursor["sync"]` set to the token value
    stored for the knowledge base being synced, or without `"sync"` when there
    is none -- then the stream starts from the beginning, enumerates everything,
    and core runs `attest_listing` after it as it does after a full `fetch`.

    Core keeps the token only when the stream ended normally in it and nothing
    in it must come again: no content change deferred by `content_limit` or
    refused for a transient reason (the embedder unavailable), no unusable
    item, and no flood of deletions refused as implausible. A content change
    refused for good (too large, unsupported, no text) counts as processed, so
    one bad file cannot hold a source for ever. Raising `ResyncRequired` keeps
    what the stream already applied, drops the token and runs `fetch` and
    `attest_listing`; any other exception fails the sync and keeps the old token.

    A list reaches a base in full only together with the content it was read
    for: with the new generation of a `content` change, or where the base
    already holds exactly that `content_hash` (for an `access` change, the hash
    the connector supplies on it -- supply it). Everywhere else core only
    narrows the stored list to it. Deletions are applied when the stream ends,
    all or none; a `content` change for the same URI cancels one only once it
    is ingested (or is exactly what the base holds).

    `content_limit` is how many content changes one sync may ingest (`None`: no
    limit). Core asks the connector because it never reads a connector's
    config. Access changes and deletions are never limited.

    A stream that reads everything again (no token, or one held after a
    deferral) should yield `content` changes with `content_hash` and `load`
    rather than a downloaded `document`: core decides what is unchanged or
    deferred before anything is downloaded.
    """

    def changes(
        self,
        config: dict[str, Any],
        cursor: dict[str, Any] | None,
        auth: AuthContext | None = None,
    ) -> AsyncIterator[SourceChange | SyncToken]: ...

    def content_limit(self, config: dict[str, Any]) -> int | None: ...


class AccessSweepingConnector(Protocol):
    """The OPTIONAL access-sweep half of the seam, resolved by `getattr` like
    `changes`. A source that follows access and whose connector has
    `sweep_access` gets every stored document's list read again on its access
    schedule (`DataSource.access_schedule_cron`, nightly by default): a source
    whose change stream does not carry sharing changes loses a revoke no other
    way.

    Core passes the URI of every document it holds live from the source, in any
    base. For each it can read, the connector yields `(uri, access,
    content_hash)`: the list as it is now and the content version it is read
    against, `RawDocument.content_hash` of the CURRENT source version, never
    reused from a previous read. It must read the list again even when the
    version is unchanged, since a list changes without the content changing.
    Core applies each like an `access` change: in full only to a base holding
    exactly that version, elsewhere it only narrows.

    A URI it does not yield (gone, unreadable, outside the configured scope) is
    hidden in every base until a later read gives it a list -- never deleted:
    deletion stays with the change stream and reconciliation. Raising fails the
    sweep; what it yielded before is applied and nothing is hidden.
    """

    def sweep_access(
        self, config: dict[str, Any], auth: AuthContext | None, uris: list[str]
    ) -> AsyncIterator[tuple[str, DocumentAccess | None, str | None]]: ...


@dataclass(frozen=True)
class BrowseEntry:
    id: str
    name: str
    is_folder: bool
    size: int | None = None
    content_type: str | None = None
    #: What the entry is, for connectors with more than files and folders
    #: (e.g. "workspace", "article"). Opaque to core; the picker shows it.
    kind: str | None = None
    #: A short hint shown beside the name, e.g. why an entry cannot be picked.
    note: str | None = None


@dataclass(frozen=True)
class FetchedFile:
    name: str
    content_type: str
    data: bytes
    #: Extracted text -- what read_context pages through.
    text: str


class BrowsingConnector(Protocol):
    """The OPTIONAL browsing half of the seam (oc8 Chat spec §5.4), resolved by
    `getattr` exactly like `AttestingConnector`: a source without it can still
    be pinned as a whole. Capas implement it; core names no vendor.

    `fetch_file` and not `fetch`: `Connector.fetch` already streams every
    document for ingestion.

    Implementations must treat `path` and `file_id` as untrusted input. Core
    only rejects literal `..` segments and control characters, so a connector
    that decodes ids (URL-encoding, base64, ...) decodes them itself and
    re-checks the DECODED value (this is what catches `%2e%2e`). They must never
    put config values or credentials in an error message.

    `fetch_file` must refuse (raise `ConnectorError`) or stop reading once the
    file exceeds `max_bytes`; core re-checks as defence in depth. Both `data`
    and `text` must be at most `max_bytes` (UTF-8 for `text`). A non-text file
    decodes `text` with `errors="replace"` or raises `ConnectorError`.

    `in_scope` is a HARD requirement for any connector that implements
    `fetch_file`: it answers whether `file_id` lies inside what THIS source's
    `config` exposes (its configured folder, drive, site, ...) -- not merely
    whether the credential can open it. A credential usually reaches far more
    than the source was set up to share, and a pinned file id is untrusted
    input, so without this check pinning would be a way to read anything the
    connection can reach. Core calls it before every `fetch_file` and when a
    file is pinned, and fails closed: a connector without `in_scope`, one that
    raises, or one that answers anything but `True` fetches nothing. When the
    connector cannot tell cheaply, it must answer `False`."""

    async def browse(
        self, config: dict[str, Any], path: str, auth: AuthContext | None = None
    ) -> list[BrowseEntry]: ...

    async def fetch_file(
        self,
        config: dict[str, Any],
        file_id: str,
        max_bytes: int,
        auth: AuthContext | None = None,
    ) -> FetchedFile: ...

    async def in_scope(
        self, config: dict[str, Any], file_id: str, auth: AuthContext | None = None
    ) -> bool: ...


class SelectableBrowsingConnector(Protocol):
    """OPTIONAL, resolved by `getattr`: browse the connector from a DRAFT
    `config`, before any source exists, so the source wizard can let the user
    pick what to ingest. `auth` is built without an OAuth connection, and only
    organisation credentials resolve through it. Treat `path` as untrusted
    input, like `BrowsingConnector.browse`."""

    async def browse_selectable(
        self, config: dict[str, Any], path: str, auth: AuthContext | None = None
    ) -> list[BrowseEntry]: ...
