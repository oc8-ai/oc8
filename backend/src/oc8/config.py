"""Application configuration, loaded from environment / .env (prefix OC8_)."""

from __future__ import annotations

from functools import lru_cache
from ipaddress import IPv4Network, IPv6Network, ip_network
from typing import Annotated
from urllib.parse import urlparse

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="OC8_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    env: str = "dev"

    # Demo mode: load the full ACME showcase seed (agents, departments, tasks,
    # approvals, bilingual EN/DE presentation) so a fresh stack can be walked
    # through as a product demo. Prefer OC8_ENV=prod + compose.demo.yml for a
    # hosted walkthrough with real password login; compose.dev.yml still pairs
    # demo with unauthenticated dev-login for local hacking only.
    demo: bool = False
    # Sign-in for the seeded ACME demo admin (only used when demo=True). Empty
    # password refuses to seed the member -- never invent a default secret that
    # could ship onto a reachable host by accident.
    demo_email: str = "demo@oc8.ai"
    demo_password: str = ""
    # Optional live answers in the demo (only used when demo=True): an oc8 AI
    # key the seed stores as the tenant's credential, so the Auto model, the
    # Copilot and every agent on Auto really answer. Empty: the demo shows its
    # seeded conversations and the models read "key missing".
    demo_opaas_api_key: str = ""
    demo_opaas_base_url: str = ""

    # Runtime DB connection (RLS-bound app role, async driver).
    database_url: str = "postgresql+asyncpg://oc8_app:oc8@localhost:5433/oc8"
    # Migration DB connection (schema owner, sync driver for Alembic).
    migration_url: str = "postgresql+psycopg://oc8_migrate:oc8@localhost:5433/oc8"

    redis_url: str = "redis://localhost:6381/0"

    # Outbound requests to an address a person typed in (live credential
    # checks, website sources) refuse private, loopback and link-local targets.
    # A self-hosted install that needs one -- an ERP on the office network, an
    # object store on the container host -- lists it here: comma-separated
    # CIDRs and/or exact hostnames (e.g. "10.20.0.0/16,host.docker.internal").
    # Default empty = nothing private is reachable. The cloud metadata
    # addresses stay refused whatever is listed.
    # It never makes an endpoint "local": see decision_local_endpoints.
    outbound_allowed_private: str = ""

    # Self-hosted decision model servers (e.g. Laya) the platform operator
    # approves as local: comma-separated CIDRs and/or exact hostnames, the
    # same format as outbound_allowed_private. A decision model a tenant marks
    # local may see restricted content, and is called on the internal
    # network, only when its URL's host (exact, case-insensitive) or every
    # address it resolves to is listed here AND every address is loopback or
    # private. Default empty = no decision model is local, so a tenant can
    # never aim one at an internal service.
    decision_local_endpoints: str = ""
    # How many decide() calls (trigger preconditions and Auto's complexity
    # estimate, oc8.decide.slots) may run at once in one process. Each check
    # can hold up to two database connections (its own and the LLM path's)
    # for up to decide's total timeout (20 s), and the pool is 5 + 10: a
    # burst of events must not drain it. The events of a poll or a push wait
    # for a slot up to that poll's or push's budget (below); only a single
    # event judged on its own (precondition_holds) gives up after 2 s. What
    # finds no slot starts its run unscreened. Auto never waits: the regex
    # answers.
    decision_max_concurrency: int = Field(default=4, ge=1, le=64)
    # The total time one poll of an event source may spend judging its
    # events' preconditions, judged at once within the slots above. What is
    # not judged when it runs out starts its run unscreened: a precondition
    # fails open, so an event is never held back or dropped for it.
    decision_poll_budget_s: float = Field(default=30.0, gt=0, le=300)
    # The same for one pushed delivery (POST /events/{capa}/webhook/...),
    # kept short: the sender waits for the answer and may retry on a slow one.
    decision_push_budget_s: float = Field(default=5.0, gt=0, le=60)

    # MCP sessions kept open between tool calls (oc8.agent.mcp_pool), per
    # process. A session belongs to one connection, one identity (the person
    # it acts for, the agent's department and the access right) and one
    # environment; it never serves another. How many sessions one such key
    # may hold at once. The calls in flight on them are bounded by the
    # adaptive limit below, and by each session's `concurrent_calls`.
    mcp_sessions_per_login: int = Field(default=5, ge=1, le=32)
    # The calls one key family (connection, identity) may have in flight at
    # once. It starts at `mcp_limit_initial`, grows by one per round of
    # successful calls up to `mcp_limit_max`, and halves when the far system
    # throttles (429/503, Retry-After, a rate-limit message, a timeout or a
    # latency spike). `mcp_limit_max` is also the most leading reads one agent
    # step starts at once.
    mcp_limit_initial: int = Field(default=2, ge=1, le=64)
    mcp_limit_max: int = Field(default=16, ge=1, le=64)
    # A session nobody used for this long is closed, by the next call of its
    # key or by the pool's sweep. Keys grow with members x connections, and
    # each open session holds a subprocess or an HTTP client.
    mcp_session_idle_s: float = Field(default=300.0, gt=0, le=3600)
    # The most sessions the pool keeps open in one process. Above it, the
    # least recently used idle ones are closed; a session in a call never is,
    # so a burst may overshoot until its calls return.
    mcp_sessions_max: int = Field(default=64, ge=1, le=1024)
    # The most sessions one tenant may hold in this process, enforced like
    # `mcp_sessions_max`. Unset: the same as `mcp_sessions_max`, so off. The
    # SaaS edition sets it per plan.
    mcp_sessions_per_tenant: int | None = Field(default=None, ge=1, le=1024)

    # Web search for every tenant that has not chosen a provider of its own
    # (oc8.websearch): "searxng" (with web_search_base_url, which may be an
    # internal cluster address), "brave" or "tavily" (with web_search_api_key).
    # Empty = no platform default. Never shown to a tenant.
    web_search_provider: str = ""
    web_search_base_url: str = ""
    web_search_api_key: str = ""

    # Plugin discovery (§13): directories scanned for plugin folders, each
    # containing a plugin.toml. Comma-separated for multiple roots, like Odoo's
    # addons_path. Operator configuration -- never taken from a request.
    capas_path: str = "capas"

    # Core UI translations: directory holding one `<locale>.po` per language
    # (oc8.i18n.catalog). Same convention as capas_path -- a relative path
    # resolved against the working directory, mounted read-only so dropping
    # in a new file needs no image rebuild, just a backend restart.
    core_i18n_path: str = "i18n"
    # Serve `#, fuzzy` ("needs editing", e.g. unreviewed machine drafts) entries
    # that carry a msgstr, like any reviewed one. Off by default: only reviewed
    # strings are served, and a language with none is not offered at all.
    # Empty msgstr entries are never served. Env: OC8_I18N_SERVE_DRAFTS.
    i18n_serve_drafts: bool = False

    # Max tool-using steps one agent run may take before it stops (§8.3). The
    # framework default; an operator may override it per agent, in either
    # direction, via agent.definition["max_steps"] (see AssignedModelPanel /
    # PATCH /agents/{id}/model-config). High rather than low by default: a
    # run that stops mid-task because it hit an arbitrary step ceiling looks
    # identical to one that finished, which is worse than a slower run.
    # Token/budget metering (oc8.metering.check_budget) is the real cost
    # backstop -- it is just checked once per run, not per step, so this is
    # deliberately a large finite number, not literal infinity.
    agent_max_steps: int = 200
    # The tenant Assistant's chat turns take far fewer steps: someone is waiting
    # for the answer, and a question that 25 steps cannot settle is better
    # answered with what was found than chased further (spec §11.2). A
    # per-agent `max_steps` on the Assistant still wins; delegated runs and
    # agent runs keep `agent_max_steps`. Env: OC8_ASSISTANT_CHAT_MAX_STEPS.
    assistant_chat_max_steps: int = 25
    # How long a model stream may send nothing -- no first chunk, or silence
    # after one -- before it is given up as a failed call, so the fallback
    # chain and the chat's empty-step round take over (the HTTP timeout alone
    # waits three minutes). A stream that keeps sending is never cut. The
    # first chunk gets longer than the silence between chunks, in three cases:
    #   - a local model (Ollama), which may load into memory first: 4x;
    #   - a call that asks the model to reason (a reasoning level or effort is
    #     set -- every model marked "can think"), since some models think
    #     without streaming anything: 4x;
    #   - any other call, which may queue at the provider: 2x.
    # 0 switches it off. Env: OC8_MODEL_STREAM_STALL_SECONDS.
    model_stream_stall_seconds: int = 45
    # Tokens (input + output, every step) one run may use before it stops;
    # an agent's `definition["max_run_tokens"]` overrides it. 0 is no limit.
    # See oc8.agent.run_limits.
    agent_max_run_tokens: int = 0

    # Stranded queued runs (oc8.runtime.reconcile.recover_stranded_runs). A run
    # is committed as `queued` BEFORE its stream entry is published, so a crash
    # or a Redis outage in between leaves it queued with nothing to start it.
    # A queued run untouched for this long, whose entry is not waiting in the
    # stream, is published again -- at most once per window, since the
    # republish itself restarts the clock. Short enough that a lost publish
    # costs minutes, long enough that a worker in the middle of picking a run
    # up is never second-guessed.
    stranded_run_after_seconds: int = 120
    # How many stranded runs one tenant may have republished per sweep, so a
    # long Redis outage ends in a measured catch-up rather than a burst.
    stranded_run_batch_size: int = 50

    # How often the event poller (oc8.events.sources) asks each polled source
    # for news, in seconds. Values below 30 are read as 30: every poll logs in
    # to someone else's server.
    event_poll_seconds: int = 60

    # Answer budget (max_tokens) for each model call of an agent step when
    # neither the agent nor its model connection sets one
    # (oc8.modelrouter.sampling.resolve_params). A reasoning model spends part
    # of it thinking before it answers, so a low value fails runs with "the
    # model used its whole answer budget"; one empty, cut-off answer is
    # retried once with twice the budget.
    default_max_tokens: int = 4096
    # Highest max_tokens a provider accepts, as `provider=tokens` pairs
    # separated by commas (e.g. "litellm=4096,ollama=8192"). A call above it is
    # cut down to it instead of being rejected, the length retry included.
    # Empty: no cap.
    provider_max_tokens: str = ""

    # Isolated agent runtime (§8.5): the control-plane internal base URL an
    # isolated agent container calls back on (compose service name by default),
    # the runtime image, and a flag to route ALL runs through the isolated
    # Docker runtime (per-agent container) rather than in-process.
    internal_base_url: str = "http://backend:8099"
    agent_runtime_image: str = "oc8-backend:latest"
    claude_code_agent_image: str = "oc8-agent-claude-code:latest"
    codex_agent_image: str = "oc8-agent-codex:latest"
    opencode_agent_image: str = "oc8-agent-opencode:latest"
    agent_isolation: bool = True
    # oc8_agents, NOT oc8_default: agent containers must land on their own
    # isolated network, which cannot reach the database or the internet.
    # oc8_default is the network the CONTROL PLANE (and postgres) sit on --
    # putting an agent container there defeats the isolation this whole
    # runtime exists for. Compose always injects OC8_AGENT_RUNTIME_NETWORK, so
    # this default only bites a bare `uvicorn`/pytest run with no env at all;
    # it must fail toward the safe network, not the reachable one.
    agent_runtime_network: str = "oc8_agents"
    # Resource limits of each isolated run container. Raise them for heavier
    # work (e.g. converting office documents needs more than 512m).
    agent_runtime_mem_limit: str = "512m"
    agent_runtime_cpu_limit: float = 1.0
    agent_runtime_pids_limit: int = 256
    # What the isolated runtime's image can do beyond the base shell, as short
    # lowercase tokens (comma-separated in OC8_AGENT_RUNTIME_FEATURES), e.g.
    # `office` for the office image (LibreOffice, Poppler, python-docx, ...).
    # A capa skill that reaches agents by itself (`auto_assign`) and names
    # `requires_runtime` applies only where every token it names is listed
    # here. Empty: no such skill applies -- the operator opts in once the
    # image is deployed. An explicit assignment is never gated by it.
    agent_runtime_features: Annotated[list[str], NoDecode] = Field(default_factory=list)
    # The preview on the card of a held upload (`oc8.previews`): page images
    # oc8 renders from the exact file the call names, in a sandbox of
    # `agent_runtime_image` with no network and the limits above. Only when
    # `office` is in `agent_runtime_features` (the image can render) and this
    # is on; the card never waits for it, and a render that takes longer than
    # the timeout leaves the card without a preview.
    preview_render_enabled: bool = True
    preview_render_timeout_s: int = 60
    # How many renders run at once in one process; the others wait their turn
    # (their timeout counts from when they start).
    preview_render_concurrency: int = 2

    # Which deployment owns the containers this process creates, stamped as the
    # `oc8.namespace` label (see oc8.sandbox.docker_driver). Two oc8 stacks
    # sharing one Docker host -- dev next to staging, or two self-hosted
    # installs on the same box -- would otherwise use the identical
    # `oc8.sandbox=1` label, and the startup reaper of one could remove live
    # containers belonging to the other. "default" only bites a single-stack
    # deployment, which cannot collide with itself.
    deployment_namespace: str = "default"

    # Container-runtime adapter (§8.5-family): the host-identical scratch root
    # a container runtime uses for per-run state (e.g. per-run session
    # folders), bind-mounted into the control plane at its OWN absolute path,
    # because a sibling container's bind mounts are resolved by the docker
    # daemon on the host, not inside this process's container. Which runtime
    # and what it stores here is a plugin concern -- core only owns the path
    # both sides must agree on.
    runtime_session_root: str = "/var/lib/oc8/sessions"

    # Evidence retention (§12.5.1). A run's session folder is what answers WHY
    # an agent did something; today nothing chains, retains or prunes it, and it
    # is three orders of magnitude bigger than the ledger. See oc8.evidence.
    evidence_sweep_enabled: bool = False
    """Archive finished runs' evidence and reduce it when its window closes.

    Off by default because this job DELETES files. Turning it on is lossless on
    its own -- the loose tree is replaced by an archive holding the same bytes,
    whose hash goes into the audit chain before anything is removed. Only
    `evidence_retention_days` makes it lossy, and that is separately opt-in."""

    evidence_archive_root: str = ""
    """Where archives are kept. Empty means `<runtime_session_root>/archive`.

    Separate from the session root so a deployment can put evidence on cheaper,
    slower, or WORM storage without moving the scratch space a live run writes
    into -- these have opposite access patterns and opposite lifetimes."""

    evidence_archive_after_minutes: int = 60
    """How long a run stays terminal before its evidence is archived.

    Not zero: the same window the container reaper uses, for the same reason --
    a resumed leg, a log read, or an operator looking at a just-failed run must
    not race the sweep."""

    evidence_retention_days: int = 0
    """How long an archive is kept before being reduced to its ledger entry.

    0 means never reduce: evidence accumulates, in archived form, until an
    operator chooses a window. §12.5.1's rule is that retention is REDUCTION,
    not deletion -- the ledger's record of what happened (and this archive's
    hash) survives the full retention period; only the ability to re-read the
    reasoning expires. Silently dropping it would turn an auditor's question
    into an unanswerable one with nobody able to say when."""

    conversation_log_retention_days: int = Field(30, ge=1)
    """How long a messenger conversation's messages are kept
    (`oc8.conversations.log`). Older ones never reach a run and are deleted
    by the daily housekeeping prune. What a run did with them stays in its
    run records, under `evidence_retention_days`."""

    # Knowledge deletion reconciliation (P2-7). A document that vanishes upstream
    # stays answerable for ever today: the sync only ever adds. These settings
    # govern the one path that can conclude "gone" from a connector's listing --
    # a machine's inference, so every default here keeps the content. See
    # oc8.knowledge.reconcile. (Superseding a re-ingested document has no flag:
    # it is reversible for the grace window, and the duplicate it prevents is a
    # live defect, not a new capability.)
    knowledge_reconcile_enabled: bool = False
    """Let an attested listing mark a vanished document, and the sweep kill it.

    Off by default because this job DELETES customer knowledge, and unlike the
    evidence sweep it is not lossless even when it works: an authoritative
    listing is the only witness that a document is gone, and a revoked token
    looks exactly like an emptied folder. The flag gates the observation too,
    not only the sweep -- a deployment that cannot act on a mark should not be
    writing marks and held-state into an append-only ledger either."""

    knowledge_missing_confirm_hours: int = 72
    """How long a document must stay absent, across two attested syncs, to die.

    Two daily cycles plus a weekend. The separation is the point, not the count:
    two syncs a minute apart during a one-minute permissions blip are not two
    observations that agree. Lowering it trades the undo window against how
    fast an upstream deletion stops being answerable."""

    knowledge_vanish_ratio_limit: float = 0.5
    """Fraction of a source's documents that may newly vanish in one listing.

    Above it the source is held and nothing is marked until a human looks. A
    credential that expired, a bucket policy that was revoked and a folder id
    that no longer resolves all present as "most of it is gone at once"; a
    customer who really did delete everything has DELETE /knowledge/sources."""

    knowledge_vanish_min_documents: int = 3
    """Floor below which the ratio above is not consulted at all.

    Ratios behave badly at small N: a two-document source losing its second
    is not evidence of a credential failure, and holding it would make the
    smallest sources the hardest to keep in sync."""

    knowledge_reduce_after_hours: int = 168
    """How long a tombstone keeps its content before the sweep destroys it.

    7 days: the undo window for an inference. §12.5.1's rule that retention is
    REDUCTION applies here too -- the chunk row and the ledger's digest of what
    was destroyed survive; only the ability to re-read the text expires, and
    until it does one route puts the document back. Operator deletes do not
    wait: a human named the object, and that is the GDPR path."""

    # Runtime-provisioner (Community privilege separation): which SandboxDriver
    # implementation `oc8.sandbox.get_sandbox_driver()` hands back. "docker"
    # (default) talks to the local Docker socket in-process, same as always.
    # "provisioner" routes every sandbox operation over HTTP to the separate
    # runtime-provisioner service instead -- the point being that the main
    # backend/worker processes then need NO docker.sock mount at all; only the
    # narrow provisioner process does. See oc8.sandbox.provisioner_driver and
    # oc8.runtime_provisioner.app.
    sandbox_driver: str = "docker"
    sandbox_provisioner_url: str = "http://runtime-provisioner:8090"
    sandbox_provisioner_token: str = ""
    sandbox_archive_timeout_s: float = 120.0
    """Longest one ``get_archive`` may take before the driver abandons it with
    ``SandboxError``: a daemon call into a dying sandbox can otherwise block
    forever."""
    sandbox_exec_default_timeout_s: float = 600.0
    """Bound on an ``exec`` whose caller gave no timeout (the provisioner
    passes it on for requests without one)."""
    sandbox_archive_max_bytes: int = 256 * 1024 * 1024
    """Largest tar the runtime-provisioner accepts or returns in one request:
    a seed, a ``put_archive`` body or a ``get_archive`` result. Above it the
    request fails with 413 instead of filling the provisioner's memory."""
    run_output_max_files: int = 1000
    """Most files one output sync pass lists in a sandbox's
    ``/workspace/output`` (``oc8.runtime.workspace``). Beyond it the rest are
    left out of that pass and a warning is logged. Each file is fetched on its
    own and capped at the attachment limit."""
    run_output_pass_max_bytes: int = 64 * 1024 * 1024
    """Most bytes one output sync pass fetches from a sandbox, counted as
    each file's listed size plus a small growth tolerance. The pass stops
    there and the next one continues. Keep it at or above the 25 MB
    attachment limit, or a file that size is never fetched."""
    run_output_pass_max_files: int = 200
    """Most files one output sync pass fetches from a sandbox; the next pass
    continues."""
    run_output_sync_interval_s: float = 60.0
    """How often a run's own output task stores ``/workspace/output`` from a
    sandbox without mounts while the leg runs."""
    run_output_final_read_timeout_s: float = 60.0
    """Upper bound on the last output pass when a leg ends, before teardown."""
    run_state_max_bytes: int = 128 * 1024 * 1024
    """Largest saved run-state tar (``oc8.runtime.run_state.RunStateStore``),
    for example a CLI home kept between legs. Larger state is refused on save;
    pass it as ``max_bytes`` to ``get_archive`` so the read stops early."""
    run_workspace_state_max_bytes: int = 256 * 1024 * 1024
    """Largest ``/workspace`` (without ``output/``) kept between legs of a run
    whose sandbox has no host directory. A larger one is dropped with a
    warning, and the next leg starts with an empty workspace."""
    run_input_max_bytes: int = 100 * 1024 * 1024
    """Most bytes of the conversation's files an isolated run's first leg puts
    into ``/workspace/input/`` (``oc8.runtime.input_files``). Newest files
    first; what does not fit is left out and named to the agent."""
    run_input_max_files: int = 20
    """Most files put into ``/workspace/input/``, with the same rule."""
    run_tool_files_max_bytes: int = 25 * 1024 * 1024
    """Most bytes of fetched files one isolated-run response (a ``/tools``
    batch, or the ``/step`` that finishes a held call) hands the shell to
    write into ``/workspace/input/``. A file past it is still kept as a run
    file; the agent is told to fetch it again on its own."""
    run_workspace_files_max_bytes: int = 200 * 1024 * 1024
    """Most bytes an isolated run's shell may hand back from its workspace as
    files of the run (``POST /internal/agent/{run_id}/files``), all together.
    The same bytes handed back again under the same name count once."""
    run_workspace_files_max_count: int = 100
    """Most files an isolated run's shell may hand back that way."""
    run_state_max_files: int = 20000
    """Most archive members (files and directories) one saved run state may
    hold. More than that and the save is refused."""

    board_record_cap_per_tenant: int = 1_000_000
    """Most data-board records one tenant may store across all boards. A write that would
    pass it is refused; boards keep history, so this is the bound on storage."""

    # Shared secret, das die eigenen service-to-service Tenant-Provisioning-
    # Route(n) dieser Instanz in `Authorization: Bearer <token>` erwarten.
    # Wird von oc8-enterprises admin/tenants-Router befüllt (Community definiert
    # das Feld, damit jede Edition dieselbe Settings-Klasse teilt); leer bedeutet,
    # dass die Route unerreichbar ist (require_service_token liefert immer 401).
    tenant_provisioning_token: str = ""

    sandbox_user: str = ""
    """``uid:gid`` for sandbox containers, empty to keep the image's user.

    Set it to the uid that owns the runtime's scratch directories on the host --
    on Linux the container cannot otherwise read a 0600 file the control plane
    wrote. Empty by default because the right value is a property of the
    deployment, not of the code. Validated below (``_validate_sandbox_user``):
    empty, ``uid``, or ``uid:gid``, both integers -- anything else fails at
    startup rather than mid-run."""

    jwt_secret: str = "dev-secret-change-me-0123456789abcdef"
    jwt_alg: str = "HS256"
    jwt_ttl_seconds: int = 3600
    # How long after signing in a Community password session may keep being
    # renewed while it is in use (`POST /auth/session/renew`). Each token
    # still lives `jwt_ttl_seconds`; this caps the chain, so a stolen token
    # cannot be kept alive forever and everyone signs in again once a day.
    session_max_seconds: int = 43200
    # How long a device stays signed in without being used (sliding): every
    # full Community password sign-in also sets an httpOnly remember cookie
    # that `POST /auth/session/refresh` swaps for a fresh access token and a
    # rotated cookie (oc8.auth.remember). 0 turns the feature off.
    remember_session_days: int = 30

    # Web Push (VAPID key pair). One pair per instance, not a tenant secret.
    # Empty keys disable push sending (checked at send time, not startup).
    vapid_public_key: str = ""
    vapid_private_key: str = ""
    vapid_subject: str = "mailto:admin@example.com"

    cors_origins: str = "http://localhost:8080,http://localhost:8081,http://localhost:8082"

    #: Proxies whose `X-Forwarded-For` is believed, as comma-separated
    #: addresses or CIDRs (e.g. "172.16.0.0/12,10.0.0.0/8"). Empty (the
    #: default) believes no one: the client address is the socket peer.
    #: Only rate limits read it (`oc8.api.deps.client_address`), never
    #: authentication.
    trusted_proxies: str = ""
    #: How many trusted proxies stand in front of the backend, the nearest
    #: included: 1 for the bundled Caddy alone, 2 with a load balancer that
    #: appends to `X-Forwarded-For` in front of it.
    trusted_proxy_hops: int = 1

    # Model Router
    ollama_base_url: str = "http://localhost:11434"
    anthropic_api_key: str = ""
    #: Ask Anthropic to cache each request's prompt prefix, so an agent step
    #: rereads the transcript it already sent at a tenth of the input price.
    anthropic_prompt_caching: bool = True
    openai_api_key: str = ""
    mistral_api_key: str = ""
    mistral_base_url: str = "https://api.mistral.ai/v1"
    default_model_provider: str = "ollama"
    default_model: str = "mistral:latest"
    default_embedding_model: str = "nomic-embed-text"
    #: How long Ollama keeps an embedding model loaded after a call (its own
    #: `keep_alive`: "30m", "2h", "-1" for always). Ollama's default of five
    #: minutes makes the first question after a pause wait for the model to
    #: load. Empty leaves Ollama's default.
    ollama_embedding_keep_alive: str = "30m"
    #: The local (Ollama) model used wherever the default above is a cloud
    #: `<provider>/<model>` that policy or the tenant's setup does not allow:
    #: memory of a tenant without that provider, a restricted base created
    #: without an explicit model. Must produce the same 768-dim vectors.
    local_embedding_model: str = "nomic-embed-text"

    # BYOK (§9): when True, a cloud completion with no per-tenant key is refused
    # rather than silently charged to the platform key. Off by default so dev and
    # an in-progress pilot keep working on the platform key.
    require_tenant_model_key: bool = False

    #: The platform's own Whisper server (OpenAI-compatible, e.g. the compose
    #: `whisper` service: `http://whisper:8000/v1`). Set, it is offered to every
    #: tenant as the keyless `local_whisper` transcriber; unset, nobody sees it.
    speech_local_url: str | None = None
    #: The model that server transcribes with; a tenant's local transcription
    #: model is created with this name. Keep it equal to OC8_WHISPER_MODEL.
    speech_local_model: str = "Systran/faster-whisper-small"
    #: How many channel voice messages, and as many chat audio files, one
    #: worker process transcribes at once (`oc8.channels.voice_job`,
    #: `oc8.chat.audio_files`; each takes up to five minutes).
    voice_worker_concurrency: int = 1

    github_webhook_secret: str = ""

    # Object storage (file attachments: chat + agent Instructions uploads).
    # Bundled-by-default, switchable via env: dev/self-hosted points at the
    # bundled MinIO container; swap these to any S3-compatible endpoint
    # (AWS S3, R2, etc.) for production without a code change. See
    # oc8.storage.s3.
    s3_endpoint: str = "http://minio:9000"
    s3_access_key: str = "oc8-minio"
    s3_secret_key: str = ""
    s3_bucket: str = "oc8-uploads"
    s3_region: str = "us-east-1"
    #: Most characters one chat file may carry into its chat's own knowledge
    #: base (spec §5.4), on top of the upload size limit. ~500k tokens, so a
    #: 300-page PDF fits; `MAX_DOCUMENT_LENGTH` still caps everything else.
    chat_file_max_chars: int = 2_000_000

    log_sql: bool = Field(default=False)
    #: Root log level for every oc8 process. INFO by default because the level
    #: only matters once something is listening at all, and until recently
    #: nothing was: no handler was ever attached, so every warning this codebase
    #: emitted was discarded. See oc8.observability.logs.
    log_level: str = Field(default="INFO")

    # Secret store (§12.3): base64-encoded 256-bit root KEK for envelope encryption.
    secret_kek: str = ""

    #: Model prices are global (oc8.api.v1.model_prices): on a deployment
    #: shared by several tenants, one tenant's admin would change every
    #: tenant's prices. True keeps the reads and refuses tenant writes; the
    #: operator maintains prices outside the tenant API.
    model_prices_read_only: bool = False

    # Third-party OAuth (§11.2). Tenant-supplied credentials take precedence;
    # these are the platform-wide fallback (design decision 2).
    google_oauth_client_id: str = ""
    google_oauth_client_secret: str = ""
    microsoft_oauth_client_id: str = ""
    microsoft_oauth_client_secret: str = ""
    #: Ask Google for the full Gmail/Drive scopes when a person connects. Off
    #: by default: those scopes are restricted and need a security assessment
    #: of the app first; the narrow set needs none.
    google_full_scopes: bool = False
    # Externally reachable base URL of THIS api — must match the redirect URI
    # registered with the provider.
    oauth_redirect_base_url: str = "http://localhost:8000"
    # Where the callback sends the browser back to.
    frontend_base_url: str = "http://localhost:8080"

    # Where people change their own sign-in email and password when an external
    # identity provider owns them (for example an OIDC provider's account page,
    # such as Keycloak's `/realms/<realm>/account`). Empty: the members screen
    # only says those details are managed by the identity provider.
    account_management_url: str = ""

    # Where the product documentation is, for the Copilot's `platform_info`
    # (it answers questions about oc8 itself from there, never from the web).
    # Point it at an internal mirror on an air-gapped install; empty leaves
    # the link out. Env: OC8_DOCS_URL.
    docs_url: str = "https://github.com/oc8-ai/oc8/tree/main/docs"

    # Audit chain MAC (§12.5 hardening): when enabled, audit_event rows are
    # hashed with HMAC-SHA256 under a key derived from secret_kek instead of a
    # bare sha256, so database access alone no longer suffices to forge
    # history. ENABLING THIS IS A ONE-WAY DOOR for a deployment: once a tenant
    # has a keyed row, append_event refuses to write an unkeyed one, so rolling
    # back to a build without this setting stops all writes. See the design
    # spec's Risks section.
    audit_mac_enabled: bool = False

    # Observability (§18). Off by default => fully inert (no provider, no exporter).
    otel_enabled: bool = False
    otel_exporter: str = "otlp"  # otlp (gRPC) | otlp_http | console | none
    otel_exporter_otlp_endpoint: str = ""
    otel_service_name: str = "oc8"
    otel_metrics_enabled: bool = True
    otel_traces_enabled: bool = True

    @field_validator("agent_runtime_features", mode="before")
    @classmethod
    def _split_runtime_features(cls, value: object) -> object:
        if isinstance(value, str):
            return [t.strip().lower() for t in value.split(",") if t.strip()]
        if isinstance(value, list):
            return [str(t).strip().lower() for t in value if str(t).strip()]
        return value

    @model_validator(mode="after")
    def _validate_sandbox_user(self) -> Settings:
        # A malformed value here would otherwise surface an hour later as a
        # raw ValueError mid-run (chowning a session dir, or worse, an int()
        # crash inside the sandbox driver) -- disconnected from the typo that
        # caused it. Same principle as _validate_audit_mac: an operator's
        # config mistake stops the process at startup, not a live agent run.
        if self.sandbox_user:
            parts = self.sandbox_user.split(":")
            if len(parts) not in (1, 2) or not all(p.isdigit() for p in parts):
                raise ValueError(
                    "sandbox_user must be empty, 'uid', or 'uid:gid' with integer "
                    f"parts, got {self.sandbox_user!r}"
                )
        return self

    @model_validator(mode="after")
    def _validate_sandbox_provisioner(self) -> Settings:
        # Same "fail at startup, not mid-run" principle as _validate_sandbox_user:
        # a missing token or a malformed URL would otherwise only surface the
        # first time an agent run tries to provision a sandbox.
        if self.sandbox_driver == "provisioner":
            if not self.sandbox_provisioner_token:
                raise ValueError(
                    "sandbox_driver='provisioner' requires sandbox_provisioner_token to be set"
                )
            parsed = urlparse(self.sandbox_provisioner_url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise ValueError(
                    "sandbox_driver='provisioner' requires sandbox_provisioner_url to be an "
                    f"absolute http(s) URL, got {self.sandbox_provisioner_url!r}"
                )
        return self

    @model_validator(mode="after")
    def _validate_audit_mac(self) -> Settings:
        if self.audit_mac_enabled:
            # Deferred import: keyprovider imports get_settings from this
            # module, so a module-level import here would be circular.
            from oc8.secrets.keyprovider import validate_kek

            try:
                validate_kek(self.secret_kek)
            except Exception as exc:
                raise ValueError(
                    f"audit_mac_enabled=True requires a valid secret_kek: {exc}"
                ) from exc
        return self

    @model_validator(mode="after")
    def _validate_otel(self) -> Settings:
        if (
            self.otel_enabled
            and self.otel_exporter in ("otlp", "otlp_http")
            and not self.otel_exporter_otlp_endpoint
        ):
            raise ValueError(
                f"otel_enabled with otel_exporter='{self.otel_exporter}' "
                "requires otel_exporter_otlp_endpoint"
            )
        return self

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def trusted_proxy_networks(self) -> list[IPv4Network | IPv6Network]:
        """`trusted_proxies` parsed; an entry that is no address or network
        is skipped (and so trusts nothing)."""
        out: list[IPv4Network | IPv6Network] = []
        for raw in self.trusted_proxies.split(","):
            if raw.strip():
                try:
                    out.append(ip_network(raw.strip(), strict=False))
                except ValueError:
                    continue
        return out

    @property
    def provider_max_tokens_map(self) -> dict[str, int]:
        """`provider_max_tokens` parsed; malformed pairs are skipped."""
        caps: dict[str, int] = {}
        for pair in self.provider_max_tokens.split(","):
            name, sep, value = pair.partition("=")
            if not sep or not name.strip():
                continue
            try:
                cap = int(value.strip())
            except ValueError:
                continue
            if cap > 0:
                caps[name.strip()] = cap
        return caps

    @property
    def capas_path_list(self) -> list[str]:
        return [p.strip() for p in self.capas_path.split(",") if p.strip()]

    @property
    def is_dev(self) -> bool:
        return self.env == "dev"

    @property
    def is_demo(self) -> bool:
        return self.demo

    @property
    def migration_async_url(self) -> str:
        """Owner role over the async driver — used by the seeder (bypasses RLS)."""
        return self.migration_url.replace("+psycopg", "+asyncpg")


@lru_cache
def get_settings() -> Settings:
    return Settings()
