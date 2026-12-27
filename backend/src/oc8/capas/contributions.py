"""Process-wide catalogue of what loaded plugins contribute (§13).

**Read this before adding anything here.** A Python module import is
process-global, but a plugin install is per tenant. This project has already
shipped that mismatch once as a Critical: ``get_hook_registry()`` was a
process-global singleton, and once hooks were dispatched from production call
sites one tenant's plugin handler fired on another tenant's events -- a
cross-tenant data leak *and* a privilege escalation.

So the two halves are deliberately split:

* **Contribution** (this module) is process-wide and keyed by **plugin id**.
  Importing once per process is unavoidable and fine.
* **Resolution** (``oc8.knowledge.connectors.registry.resolve_connector`` and
  anything like it added later) is ALWAYS filtered by the tenant's installed
  *and enabled* plugin set.

This module therefore never answers "which connector serves type X?" -- only
"what did plugin P contribute?". Do not add a flat lookup across all plugins;
that is precisely the shape that caused the earlier defect.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from oc8.channels.base import ChannelFactory
    from oc8.directory.contract import Directory, RegisteredDirectory
    from oc8.events.sources import Poller, RegisteredPoller
    from oc8.events.webhooks import Handshake, Parse, Route, Verify, WebhookSource
    from oc8.knowledge.access import AccessVerifier, PrincipalResolver
    from oc8.knowledge.connectors.base import Connector
    from oc8.knowledge.vector_indexes.base import VectorIndex
    from oc8.modelrouter.registry import ProviderEntry
    from oc8.runtime.adapter import RuntimeAdapter
    from oc8.world.own.contract import OwnFeed, RegisteredFeed


class PluginContributions:
    """Handed to a plugin's ``register()`` so it can contribute implementations.

    A plugin only ever sees its own instance, so it cannot inspect or overwrite
    another plugin's contributions.
    """

    def __init__(self, plugin_id: str) -> None:
        self.plugin_id = plugin_id
        self.connectors: dict[str, Connector] = {}
        self.vector_indexes: dict[str, VectorIndex] = {}
        self.channels: dict[str, ChannelFactory] = {}
        self.runtime: type[RuntimeAdapter] | None = None
        self.providers: dict[str, ProviderEntry] = {}
        # point -> handler callable. Registration additionally requires the
        # point to be declared in the manifest's `handles`; see lifecycle.
        self.hooks: dict[str, Callable[..., object]] = {}
        # event type -> the poller core calls for it (`oc8.events.sources`).
        self.pollers: dict[str, RegisteredPoller] = {}
        # event type -> the source a pushed event is verified and parsed by
        # (`oc8.events.webhooks`).
        self.webhook_sources: dict[str, WebhookSource] = {}
        self.trigger_options: dict[str, Callable[..., object]] = {}
        # connector type id -> who a person is for that connector's sources.
        self.principal_resolvers: dict[str, PrincipalResolver] = {}
        # connector type id -> asks the source live whether a person can still read.
        self.access_verifiers: dict[str, AccessVerifier] = {}
        # key -> reads members' own appointments, mails or chats (`oc8.world.own`).
        self.own_feeds: dict[str, RegisteredFeed] = {}
        # key -> reads who works at the company (`oc8.directory`).
        self.directory_sources: dict[str, RegisteredDirectory] = {}

    def add_connector(self, connector: Connector) -> None:
        type_id = getattr(connector, "type_id", "")
        if not type_id:
            raise ValueError("a contributed connector must have a non-empty type_id")
        self.connectors[type_id] = connector

    def add_principal_resolver(self, resolver: PrincipalResolver) -> None:
        """Maps a person to the opaque principals a source's access lists name,
        for the sources of the connector type `resolver.family`. Core uses it
        only when this same plugin contributes that connector
        (`oc8.knowledge.access.visible_principals`)."""
        family = getattr(resolver, "family", "")
        if not family:
            raise ValueError("a principal resolver must have a non-empty family")
        self.principal_resolvers[family] = resolver

    def add_access_verifier(self, verifier: AccessVerifier) -> None:
        """Asks the source, at answer time and with the person's own login,
        whether they can still read documents of the connector type
        `verifier.family`. It can only take hits away. Core uses it only when
        this same plugin contributes that connector
        (`oc8.knowledge.access.live_check`)."""
        family = getattr(verifier, "family", "")
        if not family:
            raise ValueError("an access verifier must have a non-empty family")
        self.access_verifiers[family] = verifier

    def add_vector_index(self, index: VectorIndex) -> None:
        """A query-only retrieval backend for an existing remote collection."""
        type_id = getattr(index, "type_id", "")
        if not type_id:
            raise ValueError("a contributed vector index must have a non-empty type_id")
        self.vector_indexes[type_id] = index

    def add_channel(self, channel_id: str, factory: ChannelFactory) -> None:
        """An approval channel: somewhere a human can be asked and can answer.

        A FACTORY rather than an instance, because one process serves every
        tenant and they do not share a bot: the credential and the classification
        ceiling belong to the installation, so core resolves those and asks for a
        channel built from them at the moment it needs one.

        Keyed by `channel_id` because that is what a binding row stores and what
        an inbound webhook is addressed to -- the name has to survive a restart,
        so it belongs to the plugin, not to load order.
        """
        if not channel_id:
            raise ValueError("a contributed approval channel must have a non-empty channel_id")
        if not callable(factory):
            raise ValueError("an approval channel is contributed as a factory")
        self.channels[channel_id] = factory

    def add_runtime(self, runtime: type[RuntimeAdapter]) -> None:
        """A runtime_adapter plugin supplies exactly one implementation -- an
        agent points at one plugin, so a second would be ambiguous."""
        if self.runtime is not None:
            raise ValueError("a plugin may contribute only one runtime")
        self.runtime = runtime

    def add_model_provider(
        self,
        *,
        canonical: str,
        locality: str,
        factory: object,
        available: object,
        aliases: tuple[str, ...] = (),
        supports_reasoning: bool | Callable[[str], bool] = False,
        platform_hosted: bool = False,
    ) -> None:
        """A model provider. `supports_reasoning` says whether its models can
        think, for the whole provider or per model name; it prefills a new
        model config's "Can think" switch. A provider whose adapter reads
        `req.params.reasoning` should declare it (spec 2026-11-11 §6).

        `platform_hosted` marks a service the platform runs for everyone: every
        tenant may use it while `available`, without installing the capa, and
        may transcribe with it without a key. The trust boundary is the
        operator's capas folder (whoever writes there writes the manifest
        too); within it the loader honours this only for a capa marked
        `first_party`, so a third-party capa cannot reach every tenant."""
        from oc8.modelrouter.registry import ProviderEntry

        if not canonical:
            raise ValueError("a contributed provider needs a canonical name")
        if locality not in ("cloud", "local"):
            raise ValueError("locality must be 'cloud' or 'local'")
        if not isinstance(supports_reasoning, bool) and not callable(supports_reasoning):
            raise ValueError(
                "supports_reasoning must be a bool or a callable taking the model name"
            )
        self.providers[canonical] = ProviderEntry(
            canonical=canonical,
            aliases=tuple(aliases),
            locality=locality,
            factory=factory,  # type: ignore[arg-type]
            available=available,  # type: ignore[arg-type]
            supports_reasoning=supports_reasoning,
            platform_hosted=bool(platform_hosted),
        )

    def add_hook(self, point: str, fn: Callable[..., object]) -> None:
        """Offer an in-process handler for a hook point. Offering is not
        registering: the plugin must ALSO declare the point in its manifest
        `handles`, so it cannot hook a point its consent screen never showed."""
        if not point:
            raise ValueError("a hook needs a point")
        if not callable(fn):
            raise ValueError("a hook handler must be callable")
        self.hooks[point] = fn

    def add_poller(
        self,
        event_type: str,
        poller: Poller,
        *,
        credential_type: str | None = None,
        merge: Callable[..., Any] | None = None,
        match: Callable[..., Any] | None = None,
        check: Callable[..., Any] | None = None,
    ) -> None:
        """A poller for an event this plugin declares polled in its manifest
        (`[[plugin.triggers]]` with `polled = true`). Its source is the plugin's
        name. `credential_type` is the credential type the poller reads, when
        the plugin's tools sign in with a credential; a plugin whose tools sign
        in through an OAuth connection leaves it out, and a trigger on the
        event then listens on an OAuth connection of the plugin's provider.

        An agent may have several triggers on the event, each with its own
        settings. By default each is polled on its own. With `merge(configs)
        -> config` and `match(config, payload) -> bool` core polls once for
        all of an agent's triggers, with the merged settings, and hands each
        event to the first trigger whose settings match its payload
        (`oc8.events.sources._poll_group`).

        `check(config) -> str | None` judges a trigger's settings as a whole
        when it is saved, after each one passed its own declaration: a
        sentence why they are refused ("name a channel to watch"), or None."""
        from oc8.events.sources import RegisteredPoller

        if not event_type:
            raise ValueError("a poller needs the event type it serves")
        if not callable(poller):
            raise ValueError("a poller must be callable")
        if (merge is None) != (match is None):
            raise ValueError("a poller that shares a poll needs both merge and match")
        if check is not None and not callable(check):
            raise ValueError("a poller's check must be callable")
        self.pollers[event_type] = RegisteredPoller(poller, credential_type, merge, match, check)

    def add_webhook_source(
        self,
        event_type: str,
        verify: Verify,
        parse: Parse,
        *,
        credential_type: str,
        merge: Callable[..., Any] | None = None,
        match: Callable[..., Any] | None = None,
        check: Callable[..., Any] | None = None,
        routing_field: str = "",
        route: Route | None = None,
        handshake: Handshake | None = None,
    ) -> None:
        """A source for an event this plugin declares as a webhook in its
        manifest (`[[plugin.triggers]]` with `webhook = true`): the outside
        system pushes it to `POST /api/v1/events/{plugin}/webhook/{tenant_id}`
        and cannot be polled. Its source is the plugin's name.

        `verify(headers, body, credential) -> bool` (sync or async; a sync
        one runs in a thread) says whether a call was signed for the login
        `credential` (its fields, secrets resolved), of `credential_type`.
        Core tries the organisation's own logins of that type -- never a
        person's -- and refuses a call that more than one verifies. It must
        fail closed: anything it cannot check is False.

        `routing_field` and `route(headers, body) -> str | None` go
        together: a plain, non-secret field of the login type (an app id)
        and how to read the value a call claims for it without verifying.
        Core then verifies only the one login with that value, keeps the
        value unique among the organisation's logins of the type, and can
        refuse unroutable calls cheaply while the organisation is under
        attack (`oc8.events.webhooks`). Declare it whenever the call names
        whom it is for.

        `parse(body, credential) -> list[PolledEvent]` (sync or async) turns
        a verified body into events with a stable `delivery_id`, the payload
        and summary a poller would yield. `merge`, `match` and `check` mean
        what they mean for `add_poller`: a trigger listens on the login that
        verified, and each event goes to the first of an agent's triggers
        whose settings `match` it.

        `handshake(query, credential) -> str | None` (sync or async) answers
        the platform's `GET` subscription check on the same path (Meta's
        `hub.mode`, `hub.verify_token`, `hub.challenge`): the challenge to
        echo when the check's query string is one the login `credential`
        agrees to, else None. Core asks the organisation's logins of
        `credential_type` in turn and echoes the first challenge; compare
        the token in constant time (`hmac.compare_digest`). Without it such
        a check is not found."""
        from oc8.events.webhooks import make_source

        if not event_type:
            raise ValueError("a webhook source needs the event type it serves")
        self.webhook_sources[event_type] = make_source(
            verify,
            parse,
            credential_type=credential_type,
            merge=merge,
            match=match,
            check=check,
            routing_field=routing_field,
            route=route,
            handshake=handshake,
        )

    def add_own_feed(
        self,
        key: str,
        feed: OwnFeed,
        *,
        provider: str | None = None,
        credential_type: str | None = None,
        needs_scopes: tuple[str, ...] = (),
        reads: Callable[[Mapping[str, Any]], bool] | None = None,
        when_looked_at: bool = False,
        optional: bool = False,
    ) -> None:
        """A feed of members' own appointments ("calendar"), mails ("mail") or chats: see
        `oc8.world.own.contract`. Read with members' own logins, never the
        organisation's, and shown to that member alone.

        Name the login this plugin's tools sign in with, an OAuth `provider` or a
        `credential_type`; another one is never handed over. `needs_scopes`: any one
        of them opens the feed. `reads(values) -> bool`: whether a login of that type
        has such a feed at all, by its values without passwords (POP3 has none).

        `when_looked_at`: it is read once a night and when its member looks, for a system
        that may not be asked more often. `optional`: a login without its scope is no
        fault; the feed is offered, and signing in with the scope fills it."""
        from oc8.world.own.contract import RegisteredFeed

        if not key:
            raise ValueError("a feed needs a key")
        if not callable(getattr(feed, "changes", None)):
            raise ValueError("a feed needs `changes`")
        if bool(provider) == bool(credential_type):
            raise ValueError("a feed reads one kind of login")
        self.own_feeds[key] = RegisteredFeed(
            feed,
            provider or None,
            credential_type or None,
            tuple(needs_scopes),
            reads,
            when_looked_at=when_looked_at,
            optional=optional,
        )

    def add_directory_source(self, key: str, source: Directory, *, credential_type: str) -> None:
        """Who works at the company, for "who's who": see `oc8.directory.contract`. Read
        with the app login this plugin's own setup makes (`[plugin.setup.oauth_provision]`)
        of a login of `credential_type`, never with a member's. `key` is the name of that
        directory, which the table of people has to know (`directory_person.source`)."""
        from oc8.directory.contract import RegisteredDirectory
        from oc8.directory.store import MICROSOFT

        if key != MICROSOFT:
            raise ValueError("a directory the table of people does not know")
        if not callable(getattr(source, "people", None)):
            raise ValueError("a directory needs `people`")
        if not credential_type:
            raise ValueError("a directory is read with a login")
        self.directory_sources[key] = RegisteredDirectory(source, credential_type)

    def add_trigger_options(self, name: str, source: Callable[..., object]) -> None:
        """The choices of a trigger setting that names `options_from = name`
        in this plugin's manifest: `async source(login_fields) -> [{"value":
        ..., "label": ...}]`, called with the trigger's login while a person
        edits the trigger (`oc8.triggers.options`). It must not block the
        event loop and should answer within a few seconds; core bounds, caches
        and, when it fails, falls back to a typed value."""
        if not name:
            raise ValueError("an option source needs its name")
        if not callable(source):
            raise ValueError("an option source must be callable")
        self.trigger_options[name] = source


_catalogue: dict[str, PluginContributions] = {}


def record(contrib: PluginContributions) -> None:
    _catalogue[contrib.plugin_id] = contrib


def connectors_for(plugin_id: str) -> dict[str, Connector]:
    """Connectors contributed by ONE plugin. Callers must already have
    established that the tenant is entitled to this plugin."""
    entry = _catalogue.get(plugin_id)
    return dict(entry.connectors) if entry is not None else {}


def vector_indexes_for(plugin_id: str) -> dict[str, VectorIndex]:
    """Vector indexes contributed by ONE plugin. Entitlement is the caller's
    job, same as ``connectors_for``."""
    entry = _catalogue.get(plugin_id)
    return dict(entry.vector_indexes) if entry is not None else {}


def principal_resolver_for(plugin_id: str, family: str) -> PrincipalResolver | None:
    """The principal resolver ONE plugin contributes for connector type
    `family`, or None. Entitlement is the caller's job, same as
    ``connectors_for``."""
    entry = _catalogue.get(plugin_id)
    return entry.principal_resolvers.get(family) if entry is not None else None


def access_verifier_for(plugin_id: str, family: str) -> AccessVerifier | None:
    """The access verifier ONE plugin contributes for connector type
    `family`, or None. Entitlement is the caller's job, same as
    ``connectors_for``."""
    entry = _catalogue.get(plugin_id)
    return entry.access_verifiers.get(family) if entry is not None else None


def runtime_for(plugin_id: str) -> type[RuntimeAdapter] | None:
    """The runtime contributed by ONE plugin. The caller must already have
    established that the tenant is entitled to this plugin."""
    entry = _catalogue.get(plugin_id)
    return entry.runtime if entry is not None else None


def providers_for(plugin_id: str) -> dict[str, ProviderEntry]:
    """Model providers contributed by ONE plugin."""
    entry = _catalogue.get(plugin_id)
    return dict(entry.providers) if entry is not None else {}


def channels_for(plugin_id: str) -> dict[str, ChannelFactory]:
    """Approval channels contributed by ONE plugin. Entitlement is the caller's
    job, same as everywhere else in this module."""
    entry = _catalogue.get(plugin_id)
    return dict(entry.channels) if entry is not None else {}


def contributors_of_channel(channel_id: str) -> list[str]:
    """The plugins that offer it, to name them in a log line."""
    return sorted(name for name, entry in _catalogue.items() if channel_id in entry.channels)


def hooks_for(plugin_id: str) -> dict[str, Callable[..., object]]:
    """Hook handlers OFFERED by one plugin. The caller still has to check the
    manifest declared the point."""
    entry = _catalogue.get(plugin_id)
    return dict(entry.hooks) if entry is not None else {}


def trigger_options_for(plugin_id: str) -> dict[str, Callable[..., object]]:
    """Trigger option sources contributed by ONE plugin, by name."""
    entry = _catalogue.get(plugin_id)
    return dict(entry.trigger_options) if entry is not None else {}


def pollers_for(plugin_id: str) -> dict[str, RegisteredPoller]:
    """Pollers contributed by ONE plugin, by event type. Whether a tenant may
    use one is `oc8.events.sources.polled_event_spec`'s job."""
    entry = _catalogue.get(plugin_id)
    return dict(entry.pollers) if entry is not None else {}


def webhook_sources_for(plugin_id: str) -> dict[str, WebhookSource]:
    """Webhook sources contributed by ONE plugin, by event type. Whether a
    tenant may use one is `oc8.events.webhooks.accept`'s job."""
    entry = _catalogue.get(plugin_id)
    return dict(entry.webhook_sources) if entry is not None else {}


def own_feeds_for(plugin_id: str) -> dict[str, RegisteredFeed]:
    """Feeds of members' own logins contributed by ONE plugin, by key. Whose login
    may use one is `oc8.world.own.sources`' job."""
    entry = _catalogue.get(plugin_id)
    return dict(entry.own_feeds) if entry is not None else {}


def directory_sources_for(plugin_id: str) -> dict[str, RegisteredDirectory]:
    """Company directories contributed by ONE plugin, by key. Which organisation may use
    one is `oc8.directory.source`' job."""
    entry = _catalogue.get(plugin_id)
    return dict(entry.directory_sources) if entry is not None else {}


def forget(plugin_id: str) -> None:
    _catalogue.pop(plugin_id, None)


def reset_for_tests() -> None:
    _catalogue.clear()
