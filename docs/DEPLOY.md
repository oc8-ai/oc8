# Deploying oc8 with Docker Compose

A single `docker compose up` brings up the whole stack — Postgres/pgvector,
Redis, the backend API plus its worker/ingestion-worker/scheduler, the built
frontend, and a Caddy reverse proxy that is the one external origin — for
**testing on a server**. It is not a production deployment; see *Deliberate
limits* at the end.

> **Kubernetes?** See [Helm chart](../deploy/helm/oc8/README.md) for the same stack
> on a cluster (`deploy/helm/oc8/`).

## Prerequisites

- A host with **Docker** and **Compose v2** (`docker compose version`) --
  or **Podman** (v4+, with the `podman compose` plugin) as a drop-in
  alternative, see below.
- **Network egress** from the host: the agent sandbox pulls its container image
  at run time, and the images build from public registries.
- For real agent runs the backend and worker mount the host's container-runtime
  socket (`/var/run/docker.sock` by default), which is **root-equivalent** —
  use a dedicated or disposable host, not one you share with anything you care
  about.

### Running on Podman instead of Docker

`scripts/quickstart.sh`/`.ps1` accept `OC8_CONTAINER_RUNTIME=podman` (default
is `docker`) to orchestrate the stack with `podman compose` instead of
`docker compose`, and to point the `runtime-provisioner` service's socket
mount at Podman's API socket instead of Docker's -- everything else about the
stack, including the sandbox driver code, is unchanged. (The provisioner is
the one service that owns the runtime socket; `backend`/`worker` talk to it
over HTTP.)

Enable Podman's API socket first:

- macOS: `podman machine init && podman machine start` (the socket comes up
  automatically with the machine).
- Linux: `systemctl --user enable --now podman.socket`.

Then run `OC8_CONTAINER_RUNTIME=podman ./scripts/quickstart.sh` (or set
`OC8_CONTAINER_RUNTIME=podman` once in `.env` to make it the default for this
checkout). The script fills in `OC8_CONTAINER_SOCKET` for you.

Four rootless-on-Linux specifics the quickstart handles or you must set:

- **Ports below 1024** cannot be published by an unprivileged podman
  (`net.ipv4.ip_unprivileged_port_start`). Set `OC8_HTTP_PORT=8080` (and
  `OC8_HTTPS_PORT=8443` if 443 matters) in `.env` before starting, and
  `OC8_FRONTEND_BASE_URL=http://localhost:8080` to match.
- **The runtime session root** defaults to `/var/lib/oc8/sessions`, which a
  non-root user cannot create. Set `OC8_RUNTIME_SESSION_ROOT` in `.env` to an
  absolute path you own (e.g. `~/.local/share/oc8/sessions`); compose mounts
  it at the identical path inside the containers.
- **Use a current podman-compose.** `podman compose` delegates to whatever
  compose provider is installed, and distro packages can be old (Ubuntu
  24.04 ships 1.0.6). Verified with podman 4.9 and podman-compose 1.6:
  `python3 -m pip install --user --break-system-packages --upgrade podman-compose`.
- **Image names are fully qualified** (`docker.io/library/redis:7-alpine`,
  `docker.io/oven/bun:1`, ...) in every Dockerfile and compose file, because
  Podman -- unlike Docker -- does not assume Docker Hub for a short name: on a
  host whose `/etc/containers/registries.conf` lists no
  `unqualified-search-registries`, `FROM oven/bun:1` fails the build with
  `short-name "oven/bun:1" did not resolve to an alias`. Keep new image
  references qualified the same way; the alternative is a per-host
  `unqualified-search-registries = ["docker.io"]` line, which the stack must
  not depend on.

One security difference worth knowing: **rootless Podman's socket is scoped
to the invoking user's own containers**, not root-equivalent the way the
Docker daemon socket is -- so the warning above applies to Docker and to
rootful Podman, but not to rootless Podman.

For local frontend-only work, run commands from the frontend workspace:

```bash
cd frontend
npm run lint
npm run build
```

## First bring-up

```bash
cp .env.example .env

# Fill the three required secrets:
sed -i "s|^OC8_JWT_SECRET=.*|OC8_JWT_SECRET=$(openssl rand -hex 32)|" .env
sed -i "s|^OC8_SECRET_KEK=.*|OC8_SECRET_KEK=$(openssl rand -base64 32)|" .env
sed -i "s|^POSTGRES_PASSWORD=.*|POSTGRES_PASSWORD=$(openssl rand -hex 16)|" .env

# (macOS sed: use `sed -i ''` instead of `sed -i`.)

docker compose up -d --build
docker compose logs -f migrate     # watch it apply migrations, seed, then exit 0
```

The `migrate` service runs `alembic upgrade head` and, with the default
`.env.example` values (`OC8_ENV=prod`, `OC8_SEED_ON_START=false`), nothing
else — the instance starts empty and `POST /auth/setup` creates its first
administrator. The API, worker, ingestion-worker and scheduler all wait for
`migrate` to finish, so migration runs exactly once.

If port 80 is taken, set `OC8_HTTP_PORT` in `.env` (e.g. `8090`) and re-up.

## Verify

```bash
docker compose ps                  # migrate = exited(0); the rest running/healthy
curl -s http://<host>/health       # -> {"status":"ok","version":"..."}
```

Then open `http://<host>/` in a browser: it lands on the Community setup
screen, and creating the local administrator account proves the whole path
(frontend → relative `/api/v1` → backend → Postgres) works through the single
Caddy origin, with no CORS.

For a **hosted product walkthrough** (seeded bilingual ACME data behind a real
password login, no open `dev-login`), set `OC8_DEMO_PASSWORD` in `.env` (min 8
chars) and bring the stack up with the demo override:
`docker compose -f docker-compose.yml -f docker-compose.demo.yml up -d --build`.
Sign in as `OC8_DEMO_EMAIL` (default `demo@oc8.ai`) with that password. Add a
custom domain (`OC8_DOMAIN` in `.env`) for automatic HTTPS — see the HTTPS
section below; point DNS at the host first.

For a **local hacking** stack — seeded ACME and unauthenticated `dev-login`,
never on a reachable host — use the dev override instead:
`docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build`.

`scripts/quickstart.sh`/`.ps1` wrap all three of the above (Community, Demo,
Dev) behind one interactive prompt — including the custom-domain question and
the reverse-proxy question below — instead of hand-picking `-f` files and
editing `.env`; see [Quickstart](user/quickstart.md).

## Giving agents a model

The app runs without a model, but an actual agent run needs one. Either:

- **A cloud key** — set `OC8_ANTHROPIC_API_KEY` (or `OC8_OPENAI_API_KEY` /
  `OC8_MISTRAL_API_KEY`) in `.env` and re-up; or
- **Local Ollama** —
  ```bash
  docker compose --profile ollama up -d
  docker compose exec ollama ollama pull mistral
  ```
  CPU-only Ollama is slow but works for testing. For a GPU host, add a
  `deploy.resources.reservations.devices` block to the `ollama` service per the
  Ollama docs.

A deployment that hosts the models itself can give every new organisation an
*Auto* model with its tiers already set, so nobody has to add models first: it
registers a provider with `oc8.modelrouter.auto_defaults.set_default_auto_tiers`
(given 3 s per call) in the processes that create organisations. A plain
installation registers none and starts without models, as before. What an
admin set up is never overwritten. See
[Seams for a deployment that embeds oc8](developer/architecture-overview.md#seams-for-a-deployment-that-embeds-oc8).

Two more hooks are for such a deployment. Neither does anything on a plain
installation.

**Re-applying the default Auto model.** When the deployment's default tiers
change, `oc8.modelrouter.auto_defaults.refresh_default_auto(db, tenant_id)`
brings an existing organisation along, and a service route does the same
over HTTP:

```bash
curl -X POST -H "Authorization: Bearer $OC8_TENANT_PROVISIONING_TOKEN" \
  http://backend:8099/admin/tenants/<tenant-id>/default-auto
# 200 {"result": "created" | "updated" | "unchanged" | "skipped", "reason": null | "<code>"}
```

The route is outside `/api/v1`, takes the service bearer
(`OC8_TENANT_PROVISIONING_TOKEN`; while that is empty every request gets
401), answers 404 for an organisation that does not exist, and commits what
it changed. `created`: the organisation had no Auto model. `updated` /
`unchanged`: its Auto model is the one oc8 created from the defaults and
nobody edited it since; its tiers now are the provider's. `skipped`: nothing
was written -- no provider is registered or it had no answer, or the Auto
model is an admin's. An Auto model counts as an admin's once it was made or
edited on the Models page (any edit, also one that changes nothing), once a
tier's model was pointed at another provider or model, and when it was
created by a release before 0.29.0, which did not mark its own. A refresh
only sets the tiers: Oscar's model stays the one that was chosen, and a
model no tier uses any more is kept. An edit an admin saves while the
refresh is waiting for the provider is kept too.

An organisation **without** an Auto model gets one -- also when an admin
deleted it on purpose. Nothing records that it was removed, so do not run the
refresh for every organisation on a schedule if admins may delete theirs.

`reason` is set only with `skipped`, and is logged as well:

| `reason` | Meaning | Try again? |
| --- | --- | --- |
| `provider_missing` | no provider is registered in this process | after registering one |
| `provider_none` | the provider has no defaults for this organisation | no |
| `provider_error`, `provider_timeout` | the provider raised, or took more than 3 s | yes |
| `db_error` | the database refused or failed | yes |
| `refused` | the defaults break a rule of the models API (see the log) | after correcting them |
| `admin_owned` | the Auto model is an admin's | no |
| `several_autos` | the organisation has more than one Auto model | no |

A refresh that created or updated the Auto model writes an audit event
(`model_router` / `default_auto_refresh`, actor `system`). The bundled Caddy does not publish
`/admin/`: call the backend directly from inside your network, and keep the
path off the public internet.

**Token weights.** `oc8.metering.set_model_token_weights({"<model id>": 3.0})`
makes a model's tokens count for more against the limits: a call it answered
is booked with `ceil(tokens * weight)`, input and output each rounded up on
their own, and the monthly budgets (organisation, department, provider) sum
those. The key is the model id as configured on the Models page
(`ModelConfig.model`) of the model that answered -- behind an Auto model or
after a fallback, the model that did answer -- matched exactly: no provider
prefix, case-sensitive. A model without a weight counts once; a weight below
1 or above 1000, or one that is not a finite number, is refused with
`ValueError`; `None` clears the weights.

What it changes and what it does not:

- **Cost figures** are priced on the tokens the provider counted, which a
  weighted usage record keeps beside the counted ones (`rawTokensIn` /
  `rawTokensOut` in the usage export). A weight never changes a cost.
- **Token figures** in the Cost Center are the counted ones, the same number
  the budget shows. Its "from cache" share compares the provider's cached
  tokens with the counted input, so it reads low for a weighted model.
- **A budget set in money** is converted to a token limit when it is saved:
  the amount at the price of the scope's most-used model, multiplied by that
  model's weight, so the budget still allows about the amount entered. It is
  an estimate as soon as several models with different prices or weights are
  used, and a budget saved before a weight was registered keeps its old
  limit until it is saved again.
- **The per-run token limit** (`OC8_AGENT_MAX_RUN_TOKENS`, or an agent's own)
  counts the provider's tokens, not the weighted ones.
- **It is only a control where the deployment decides which models an
  organisation can use.** The key is a configured model id, matched exactly:
  an organisation that may add models of its own can add the same model
  under another id or through another provider, and it counts once.

The weights live in the process, not in the database. Register them at
startup in **every** process that books usage -- the API, the worker and
whatever serves the LLM gateway (`/llm`) -- or the calls a process without
them makes count once. They apply to calls booked from then on; usage records
are never rewritten.

## Local transcription (Whisper)

The optional `whisper` service (profile `speech`) runs a self-hosted
speech-to-text server. Compose cannot tell the backend that a profile is
running, so set **both** lines in `.env`, then re-up:

```bash
COMPOSE_PROFILES=speech
OC8_SPEECH_LOCAL_URL=http://whisper:8000/v1
```

Every organisation is then offered **Local transcription (Whisper)** under
Settings → Speech, without an API key. Leave `OC8_SPEECH_LOCAL_URL` empty when
the profile is not running, or dictation with it fails. `OC8_WHISPER_MODEL`
picks the model (default `Systran/faster-whisper-small`); the first start
downloads it into the `oc8-whisper` volume before it serves anything (the
health check allows 15 minutes), later starts reuse it. On Helm,
`whisper.enabled=true` sets the URL for you; `whisper.model`,
`whisper.storage` and `whisper.resources` size it.

The server is [speaches](https://github.com/speaches-ai/speaches)
(OpenAI-compatible faster-whisper). It has no published port: only the
backend and the worker reach it. It is metered like any other transcriber
(the member's daily dictation minutes, see *Dictation and reading answers
aloud*).

**CPU or GPU.** The bundled image (`ghcr.io/speaches-ai/speaches:0.8.3-cpu`)
runs on a CPU with int8 weights: `small` (the default, multilingual) is fast
enough on a CPU; `Systran/faster-whisper-medium` is more accurate (German too)
at about three times the CPU time and memory. Give the service the cores and
memory the model needs (`whisper.resources` on Helm). For a GPU use the
`-cuda` tag of the same version: in Compose override the `whisper` service's
`image` and reserve the device (`deploy.resources.reservations.devices` with
`driver: nvidia`, `capabilities: [gpu]`); on Helm set
`images.whisper.tag=0.8.3-cuda` and
`whisper.resources.limits."nvidia.com/gpu"=1` on a cluster with the NVIDIA
device plugin. A GPU makes the larger models (`medium`, `large-v3`) fast.

## Prebuilt agent runtime images

The sandbox images for oc8's agent runtimes are published to GitHub Container
Registry for `linux/amd64` and `linux/arm64`, so you can pull them instead of
building them. They are built from this repository by
[`.github/workflows/agent-images.yml`](../.github/workflows/agent-images.yml)
and smoke-tested on both platforms before they are pushed.

| Image | Runtime | Setting |
| --- | --- | --- |
| `ghcr.io/oc8-ai/agent-claude-code` | Claude Code | `OC8_CLAUDE_CODE_AGENT_IMAGE` |
| `ghcr.io/oc8-ai/agent-codex` | Codex | `OC8_CODEX_AGENT_IMAGE` |
| `ghcr.io/oc8-ai/agent-opencode` | OpenCode | `OC8_OPENCODE_AGENT_IMAGE` |
| `ghcr.io/oc8-ai/agent-isolated` | Isolated shell | `OC8_AGENT_RUNTIME_IMAGE` |
| `ghcr.io/oc8-ai/agent-isolated-office` | Isolated shell with an office toolchain (LibreOffice, poppler, python-pptx/docx, pptxgenjs) | `OC8_AGENT_RUNTIME_IMAGE` |
| `ghcr.io/oc8-ai/agent-runtime-base` | Shared base of the three CLI images | (build argument `BASE_IMAGE`) |

### Tags

| Tag | Built from |
| --- | --- |
| `X.Y.Z`, `X.Y` | release tag `vX.Y.Z` |
| `latest` | `main` |
| `dev` | `dev` |
| `<commit sha>` | that commit on `main` or `dev` |

Pin a release tag or a commit sha in production; `latest` and `dev` move.

### Using them

With Docker Compose, set the images in your `.env`:

```bash
OC8_CLAUDE_CODE_AGENT_IMAGE=ghcr.io/oc8-ai/agent-claude-code:latest
OC8_CODEX_AGENT_IMAGE=ghcr.io/oc8-ai/agent-codex:latest
OC8_OPENCODE_AGENT_IMAGE=ghcr.io/oc8-ai/agent-opencode:latest
OC8_AGENT_RUNTIME_IMAGE=ghcr.io/oc8-ai/agent-isolated:latest
```

`OC8_AGENT_RUNTIME_IMAGE` defaults to the full backend image
(`oc8-backend:latest`). `agent-isolated` is a slimmer alternative: it holds
the `oc8` package and its dependencies only, with no capas or frontend, runs as
uid 1000, and starts `/opt/venv/bin/python -m oc8.isolated_shell` like the
backend image does. With either of the two isolated images, set
`OC8_SANDBOX_USER=1000:1000` (recommended): the files oc8 puts into a run's
`/workspace` are then that user's own. Without it they belong to root and are
opened to every user of the run's container instead, which also works.

**The nanoclaw runtime needs `OC8_SANDBOX_USER=1000:1000`.** Its image runs as uid 1000, and
the session folders oc8 creates for it belong to root unless this is set: every run then ends
with `EACCES: permission denied, mkdir '/workspace/agent/memory'`.

`agent-isolated-office` is `agent-isolated` plus a headless LibreOffice,
poppler, fonts and the python and node libraries the document skills use to
create and render Word, Excel, PowerPoint and PDF files. It is far larger, and
converting documents needs more room than the default sandbox limits, so raise
them with it, and declare what the image offers so the document skills reach
agents (`OC8_AGENT_RUNTIME_FEATURES`, below):

```bash
OC8_AGENT_RUNTIME_IMAGE=ghcr.io/oc8-ai/agent-isolated-office:latest
OC8_AGENT_RUNTIME_MEM_LIMIT=2g
OC8_AGENT_RUNTIME_CPU_LIMIT=2
OC8_AGENT_RUNTIME_PIDS_LIMIT=512
OC8_SANDBOX_USER=1000:1000
OC8_AGENT_RUNTIME_FEATURES=office
```

`OC8_AGENT_RUNTIME_FEATURES` (comma-separated, empty by default) names what
the isolated runtime's image can do beyond the base shell. A capa skill that
is assigned to agents automatically and needs such a feature (the document
skills of the `microsoft365` and `google_workspace` capas need `office`)
reaches agents only while every feature it needs is listed. Leave it empty and
nothing changes for any agent; a skill an admin assigns explicitly is never
held back by it.

The limits apply to every isolated run container and default to `512m`, `1`
CPU and `256` processes; Docker Compose passes all three through from `.env`.
Isolated run containers reach the control plane's internal API
(`OC8_INTERNAL_BASE_URL`) only: on Docker that is enforced by the internal
`oc8_agents` network; on Kubernetes the runtime asks the provisioner for
`egress="restricted"`, which must still allow that address. The internet is
reached only through `fetch_url` and `web_search`, which ask a person first
(see *Web search*).

### Building them yourself

```bash
docker build -f capas/claude_code_runtime/Dockerfile.base -t oc8-agent-runtime-base:latest capas/claude_code_runtime
docker build -t oc8-agent-claude-code:latest capas/claude_code_runtime
docker build -t oc8-agent-codex:latest capas/codex_runtime
docker build -t oc8-agent-opencode:latest capas/opencode_runtime
docker build -f backend/Dockerfile.isolated -t oc8-agent-isolated:latest backend
docker build -f backend/Dockerfile.isolated-office -t oc8-agent-isolated-office:latest backend
```

Built locally, the images keep the `oc8-agent-*` names the settings default
to. The CLI images build `FROM oc8-agent-runtime-base:latest` unless you pass
`--build-arg BASE_IMAGE=<image>`.

## Kubernetes (Helm)

For clusters, use the chart in `deploy/helm/oc8/` (same components as Compose).

```bash
# Build and push/load images first — see deploy/helm/oc8/README.md
export OC8_JWT_SECRET=$(openssl rand -hex 32)
export OC8_SECRET_KEK=$(openssl rand -base64 32)
export POSTGRES_PASSWORD=$(openssl rand -hex 16)

helm upgrade --install oc8 ./deploy/helm/oc8 \
  --namespace oc8 --create-namespace \
  --set secrets.jwtSecret="$OC8_JWT_SECRET" \
  --set secrets.secretKek="$OC8_SECRET_KEK" \
  --set secrets.postgresPassword="$POSTGRES_PASSWORD"
```

Capas are not baked into the image — mount `capas/` via `backend.capas.hostPath` or a
PVC. Agent sandboxes (Docker socket) are off by default on Kubernetes.

## HTTPS

For a real domain, set `OC8_DOMAIN` in `.env` (the quickstart scripts ask for
this too) and re-up. Caddy provisions and renews a Let's Encrypt certificate
automatically. Point the domain's DNS at the host first.

### Behind your own reverse proxy

If another proxy on the host (nginx, Traefik, another Caddy) already owns
the domain and its TLS certificate, oc8's own Caddy must not also try to
bind `:80`/`:443` or provision one. Set `OC8_HTTP_PORT=127.0.0.1:<port>` and
leave `OC8_DOMAIN` empty, then point your proxy's upstream at that
`127.0.0.1:<port>` over plain HTTP. Set `OC8_FRONTEND_BASE_URL` to the
externally visible `https://...` URL your proxy serves this under, so
generated links (e.g. password-reset emails) resolve correctly.

### Client addresses behind proxies

Some limits are kept per client address, for example the inbound webhooks
of tool packs (`/api/v1/events/{capa}/webhook/{tenant_id}`). The backend
learns a client's address from `X-Forwarded-For`, but only from proxies it
is told to trust; from anyone else it uses the address the connection came
from. These addresses are only ever used for limits, never to authenticate.

- `OC8_TRUSTED_PROXIES`: comma-separated addresses or CIDRs of the proxies
  that may set `X-Forwarded-For`. Empty believes no one: then every caller
  behind a proxy shares the proxy's address and one rate-limit bucket, and
  the backend logs a warning once when it sees the header.
- `OC8_TRUSTED_PROXY_HOPS`: how many trusted proxies stand in front of the
  backend, the nearest included. `1` (default) for Caddy alone; `2` when a
  load balancer that appends to `X-Forwarded-For` sits in front of Caddy.

The header is read from the right, so a client cannot choose its own address
by sending one.

**Docker Compose default.** Caddy sits alone on the `edge` network
(`10.250.99.0/24`) at the fixed address `10.250.99.10`, and
`OC8_TRUSTED_PROXIES` defaults to exactly that address. The private ranges as
a whole are deliberately not trusted: agent containers also reach the
backend, and any trusted address can pick its rate-limit bucket. If the
subnet collides with a network on your host, set `OC8_EDGE_SUBNET` and
`OC8_EDGE_CADDY_IP` together in `.env`. The default lies outside the address
pools Docker hands out itself (`172.17.0.0/16`-`172.31.0.0/16`,
`192.168.0.0/16`).

**More than one stack on a host** (a second install, an E2E stack started
from a worktree with its own project name): every stack creates its own
`edge` network, and two networks cannot share a subnet. Give every extra
stack its own /24 by setting both variables in its `.env`, e.g.
`OC8_EDGE_SUBNET=10.250.100.0/24` and `OC8_EDGE_CADDY_IP=10.250.100.10` for
the second, `10.250.101.0/24` and `10.250.101.10` for the third. Otherwise
the second `docker compose up` fails with "Pool overlaps with other one on
this address space".

Give every extra stack its own `OC8_DEPLOYMENT_NAMESPACE` as well, for example
`staging`, and its own `OC8_AGENT_RUNTIME_NETWORK`. Each stack clears away the agent
containers that are left over in its namespace, and two stacks that are both called
`default` can remove each other's while agents work in them. Set the name before the
stack runs its first agent: containers made under the old name are no longer cleared
away and have to be removed by hand. Until 0.91.5 the shipped Compose file did not pass
this setting on.

**Helm default.** `oc8.trustedProxies` trusts the private ranges
(`10.0.0.0/8,172.16.0.0/12,192.168.0.0/16`), so the bundled Caddy pod or an
ingress controller works out of the box. Trusting no one instead would put
every caller from the internet into Caddy's one bucket, which a forger can
exhaust for everyone: worse than the in-cluster risk this default carries.
That risk: any pod that can reach the backend Service directly can choose
its own rate-limit bucket. So narrow `oc8.trustedProxies` to the CIDR your
Caddy or ingress pods run in when other workloads can reach the backend
Service (no NetworkPolicy keeping them out). With
`backend.containerSocket.enabled`, narrowing is required: agent sandbox
containers then reach the backend NATed to the node's address, which the
private ranges include. The install notes warn when the socket is on and the
default is unchanged.

The Caddy Service needs to keep the client's address for per-client limits.
A `LoadBalancer` service does so with `externalTrafficPolicy: Local`, which
the chart sets by default for that type (`caddy.service.externalTrafficPolicy`;
set `Cluster` to opt out). With `Cluster`, a `NodePort` service, or a
load balancer that terminates connections itself, Kubernetes or the load
balancer replaces the client's address with its own unless it passes it on
(the PROXY protocol, or `X-Forwarded-For` from an L7 load balancer, see
below).

**Change them when:**

- *Your own proxy sits in front of Caddy* ("Behind your own reverse
  proxy" above): set `OC8_TRUSTED_PROXY_HOPS=2`. Caddy only passes on the
  header your proxy set when it trusts your proxy itself: add your proxy's
  address to Caddy's `trusted_proxies` option (global `servers` option, or
  `reverse_proxy`), or Caddy replaces the header with your proxy's address.
- *A cloud load balancer in front of an ingress* (Kubernetes): trust the
  ingress controller's pods, and set `trustedProxyHops` to the number of
  proxies that append to the header. That is `2` when the load balancer
  appends one, for example an L7 load balancer. It is `1` when the load
  balancer passes connections through (L4 with `externalTrafficPolicy:
  Local` or the PROXY protocol), because then the ingress sees the client
  directly.

## Enabling the audit MAC (advanced, off by default)

`OC8_AUDIT_MAC_ENABLED` keys the audit hash chain. It is **off by default** and
not part of a normal bring-up. Before enabling it, understand that this is a
one-way door: once a tenant is keyed, a rollback to a build without the setting
stops writes, and turning the flag on over an existing chain requires
`docker compose run --rm backend oc8 audit-adopt-checkpoints` followed by a full
verify.

## Pruning run evidence (off by default)

Every agent run leaves a session folder on disk — the transcript, the standing
instructions it was given, its session state. That is the *evidence* half of the
audit trail: what answers **why** an agent did something, as opposed to
the ledger, which answers **what** it did. Nothing prunes it, and it is far
larger than the ledger. Measured on the dev box: 134 MB for 406 runs, growing
with every run.

`OC8_EVIDENCE_SWEEP_ENABLED=true` turns on a sweep (worker housekeeping timer,
or `docker compose run --rm backend oc8 evidence-sweep` by hand) that, for each
finished run past `OC8_EVIDENCE_ARCHIVE_AFTER_MINUTES` (default 60):

1. packs the folder into one `.tar.xz` under `<session root>/archive/<agent>/`,
2. writes an `evidence.archived` entry into the tenant's audit hash chain
   carrying the archive's SHA-256, **and commits it**,
3. only then deletes the loose folder.

Nothing is lost: the archive holds the same bytes and is readable with nothing
but a Python standard library. What it does drop is what the container runtime
wrote for *itself* — on the dev box that was 34 % of all bytes, mostly an
undeliverable telemetry spool — and the ledger entry records how many bytes were
dropped, so it is visible rather than silent.

Measured on that same tree: **134 MB → 11 MB**, 6,273 files → 588, and the chain
still verifies (`oc8 audit-verify --full --once`).

`OC8_EVIDENCE_RETENTION_DAYS` is separate and defaults to **0 = never**. A
non-zero value is the only lossy part: when an archive is older than the window
it is replaced by an `evidence.reduced` entry naming its hash, so the proof of
what happened survives while the ability to re-read the reasoning expires. Set
it deliberately, not to save space you have.

## Reaching systems on your own network

Live credential checks ("Check connection"), website knowledge sources and the
calls agents make to Odoo directly (without the add-on) refuse private, loopback
and link-local addresses by default, so a typed-in URL cannot be used to probe
your internal network. If a connected system lives there (an ERP on a LAN host, an object store on the container host), allow it
with `OC8_OUTBOUND_ALLOWED_PRIVATE` in `.env` (Helm: `oc8.outboundAllowedPrivate`):
comma-separated CIDRs and/or exact hostnames, for example
`10.20.0.0/16,host.docker.internal`. Cloud metadata addresses
(`169.254.169.254`, `fd00:ec2::254`) stay refused whatever is listed.

Every tool server that oc8 starts itself (stdio) gets this list in its
environment, third-party ones included. It holds no secrets, but it does name
your networks and hosts.

### Trusting a private certificate authority

Certificates are always verified. If a system on your network has a
certificate from your organisation's own certificate authority (a mail server,
say), oc8 can trust that CA in one of two ways:

- **For one login:** some login types have a CA certificate field (the email
  capa's mailbox does). Paste the CA's certificate (PEM) there. It is trusted
  for that login only, besides the usual public CAs.
- **For the whole deployment:** set `SSL_CERT_FILE` (a bundle file) or
  `SSL_CERT_DIR` (a hashed certificate directory) on the backend, worker and
  scheduler, and mount the file into those containers. Core uses it for its
  own connections and passes both variables on to every tool server it
  starts.

`SSL_CERT_FILE` **replaces** the system trust store; it does not add to it.
Point it at the system CA bundle with your CA appended, never at your CA
alone, or every tool server stops trusting public certificates (Microsoft,
Google, any SaaS API). For example:

```bash
cat /etc/ssl/certs/ca-certificates.crt my-ca.pem > oc8-ca-bundle.pem
```

`docker-compose.yml` does not pass `SSL_CERT_FILE` through from `.env`, so set
it in a `docker-compose.override.yml`, for each of `backend`, `worker` and
`scheduler`:

```yaml
services:
  backend:
    environment:
      SSL_CERT_FILE: /etc/oc8/oc8-ca-bundle.pem
    volumes:
      - ./oc8-ca-bundle.pem:/etc/oc8/oc8-ca-bundle.pem:ro
  # worker and scheduler: the same two entries
```

Leave the variable unset rather than empty when you do not use it.

## Web search

Agents can search the web when their organisation has a search provider.
Each organisation can pick its own provider under Settings. Without that, the
platform default applies.

Who searches:

- **Oscar** searches on a turn where the person switches **Web** on,
  and only then.
- **Every other agent** is offered web search on each of its runs — a chat
  with it, a schedule, a trigger, a webhook, a task delegated to it — and
  asks a person before its first search of the run, unless its own
  **Web search** switch is off (agent page → Configuration; on by default,
  also for agents that existed before the switch did). Whoever may edit the
  agent's configuration sets it, and like every such change it takes effect
  when the agent's version is published. A message's Web switch does not
  override it. A task Oscar hands to an agent follows that agent's
  switch, whether or not the person had Web on for the message.

Every search asks first. The first `web_search` of a run, and the first
`fetch_url` to each host, wait for a person's approval -- for Oscar
and every other agent, on every kind of run, whatever the agent's autonomy
(a query or a URL can carry data out). Once approved, later searches and
fetches to that host pass for the rest of the run. A run nobody watches
(a schedule, a trigger) therefore waits on its first web call until one of
the agent's department approvers answers it. In a chat, what the person
approved themselves does not ask: a search on a message to Oscar they sent
with **Web** on, and a host they wrote in their own message. A web card
raised on a person's own chat turn comes to them first, in the chat, and
offers **Always allow** for that host (or for web search) for that agent;
an agent's department approvers decide after them (not for Oscar).
A redirect to a host nobody approved is not followed: the agent has to
call `fetch_url` on that host directly, which asks. See *Upgrading to
0.42.0* under *Operating notes*.

The limits are the same for all of them: at most six searches per run, never
on a run that holds restricted content (a search query leaves the
organisation), and every search is in the audit trail without its results.
A search the limits refuse is refused without asking anybody.
A task handed on by a run that holds restricted content starts restricted
too, so the agent that receives it does not search either.

Volume and cost: six searches is the limit of one run, not of an agent. A run
that is woken again, or a schedule or trigger that fires often, adds up. With
a paid provider (Brave, Tavily) that costs money; with the bundled SearXNG the
search engines may slow down or block your server. Switch web search off for
agents that do not need it.

What the restricted rule does not cover: only knowledge classified as
restricted marks a run restricted. An agent that runs unattended may still
put text from a trigger's payload or from a connected system into a search
query, although it is told to search with public terms only. Switch web
search off for agents that handle such data.

**Docker Compose brings a default with it.** The stack runs a
[SearXNG](https://docs.searxng.org/) container (`searxng`, configured in
`deploy/searxng/settings.yml`) and points the platform default at it, so the
Web switch and the agents' web search work without an account or a key. It
publishes no port: only the backend and the workers reach it, and it sends the
search to public search engines from your server's address. A search is made
only when an agent calls `web_search` on a run that is offered it (see *Who
searches* above). Engines may slow down or block a server that searches a lot;
for heavy use pick Brave or Tavily, or your own SearXNG.

To run without it, set `OC8_WEB_SEARCH_PROVIDER=off` in `.env` and start the
stack with `--scale searxng=0`. The Helm chart does not include SearXNG; there
the default stays empty until you set `oc8.webSearch.*`.

To use another default, set it in `.env`:

| Variable | Meaning |
| --- | --- |
| `OC8_WEB_SEARCH_PROVIDER` | `searxng`, `brave` or `tavily`; `off` for none. Unset: the bundled SearXNG under Docker Compose, no default elsewhere. |
| `OC8_WEB_SEARCH_BASE_URL` | SearXNG only: its address, e.g. `http://searxng:8080`. |
| `OC8_WEB_SEARCH_API_KEY` | Brave or Tavily only: the API key. |

Helm: `oc8.webSearch.provider`, `oc8.webSearch.baseUrl` and `oc8.webSearch.apiKey`
(the key is kept in the chart's Secret).

Web search is offered only to agents on the in-process and isolated runtimes;
an agent on an external runtime that reaches oc8 through the MCP gateway
(nanoclaw and the Claude Code, Codex and OpenCode images) is not offered
`web_search`, whatever its switch says.

An organisation's own setting wins over the default, and an organisation can
switch web search off for itself (Settings → Web search → **Off**): then
neither Oscar nor any agent searches, whatever an agent's own switch
says. The default's address and key are never
shown to an organisation. The default SearXNG host may be an internal address
(a container or cluster service); every other address follows the rules in
*Reaching systems on your own network*: an organisation's own SearXNG on an
internal host works only once that host is listed in
`OC8_OUTBOUND_ALLOWED_PRIVATE`.

For a self-hosted SearXNG, its `settings.yml` must allow JSON answers and must
not rate-limit oc8 (its limiter is meant for browsers; oc8 is one internal
client making every request):

```yaml
search:
  formats: [html, json]
server:
  limiter: false
```

## Oscar's chat turns

A chat turn with Oscar takes at most 25 steps per leg: a turn that waits for an
approval or an answer, or picks up a delegated result, continues with a fresh
25. When they run out, or a step ends without text after the turn's tool
calls, Oscar answers once more without tools from what it found, and
says what it could not find. The same goes for a turn stopped by the run's
token limit or by a call repeated without progress: it makes that one
tool-less answer call even though the token limit was reached, so the
person gets an answer; agent runs end on the bare line. Agents,
Oscar's delegated work and its
follow-ups keep the agents' budget (200 steps, or an agent's own); a
follow-up that runs out of steps still answers. Oscar answers questions
about oc8 itself and the organisation's plan from the platform (the
`platform_info` tool) and the documentation link, not from the web.

A hosted offering that sells plans registers a plan provider
(`oc8.licensing.set_plan_info_provider`, given 3 s per call); until one is
registered, set `OC8_DOCS_URL` to your pricing/docs page, which Oscar
then names for plan questions.

| Variable | Meaning |
| --- | --- |
| `OC8_ASSISTANT_CHAT_MAX_STEPS` | Steps one Oscar chat turn may take. Default `25`. A `max_steps` set on Oscar itself wins. |
| `OC8_DOCS_URL` | The documentation link Oscar gives for questions about oc8. Default: the public docs on GitHub; point it at an internal mirror on an air-gapped install, or set it empty to leave the link out. |
| `OC8_MODEL_STREAM_STALL_SECONDS` | How long a model may send nothing -- no first piece of an answer, or silence in the middle of one -- before the call is given up. Default `45`; `0` switches it off. |

Helm: `oc8.assistantChatMaxSteps`, `oc8.docsUrl` and
`oc8.modelStreamStallSeconds` (unset keeps the defaults; `docsUrl: ""`
leaves the link out, `modelStreamStallSeconds: 0` switches the limit off).

**A model that goes silent.** A provider that accepts a request and then
sends nothing used to be waited on for three minutes. Now such a call is
given up after `OC8_MODEL_STREAM_STALL_SECONDS` and treated like a dropped
connection: the model's fallbacks are tried. If none answers, a chat turn
is not asked a second time -- that would be the same wait again -- and ends
with a line saying no answer could be put together; an agent run fails, as
it did on a timeout. A model that stops in the middle of an answer keeps
what it wrote, with a line saying the answer was cut off. This applies to every
streamed model call (agents, Oscar, the LLM gateway), not only
Oscar's. A model that keeps sending -- its thinking counts -- is never cut,
however long the whole answer takes. The first piece of an answer gets
longer than a pause in the middle of one:

- a local model (Ollama, or any model whose locality is set to *local*) gets
  four times the limit (180 s at the default), because it may first load the
  model into memory;
- a call that asks the model to think -- every model marked *Can think*,
  unless its effort is switched off -- gets four times the limit too, because
  some models think without sending anything until they are done;
- any other call gets twice the limit (90 s), because a request may wait in
  the provider's queue.

The longer wait lasts until the model writes its first text, thinking or tool
call; after that the plain limit applies to all three. Anything the provider
sends counts as a sign of life -- content, a usage report, a keepalive
comment or a ping -- so a model that is working behind keepalives is never
cut. Only a connection on which nothing at all arrives is given up.

A call that was given up is booked with the token figures the provider had
reported by then, or with an estimate when it had written text but reported
nothing. A call that sent nothing at all is booked with nothing, because oc8
cannot know whether the provider counted it; if your provider bills such
calls, its invoice will be slightly above oc8's usage figures.

**Which model answers a chat turn on Auto.** An *Auto* model picks its fast,
balanced or strong tier from what the person wrote in this turn: a short
question goes to the fast tier; a request to analyse, compare, justify or
plan (English or German), an attached image or a longer input to the
balanced one; a long document (over 12 000 characters), pasted or attached
as a file, to the strong one. Only the size of an attached file counts, not
its wording. The system prompt, the earlier conversation and the tools on
offer do not count. A tool error, an empty tool result or -- with *Cascade verify* on
-- an answer that fails its check still moves the run up one tier for the
rest of it. Each decision is in the audit log (`model_router` /
`auto_route`) with what it was based on.

With a decision model (see *Decision models* below), the decision model can
score the turn instead of the keyword rules; that is off until an admin turns
*Compare decision-model routing before using it* off on the Auto model.
Without a decision model nothing changes.

Every chat turn is judged on its own, also a short follow-up to a hard
question ("and for last year?"): it goes to the fast tier. Where that is not
wanted, turn on *Cascade verify* for the Auto model, or pick a fixed model
for the chat. The tier an agent settled on in earlier runs (shown on the
agent as its learned tier) is applied only to runs nobody is chatting in --
scheduled, triggered and delegated work -- and is neither applied to nor
changed by a chat turn. Learned tiers from before 0.25.0 are ignored: they
were all "strong", for the reason above, and each agent learns its tier
again from its next runs.

## Running Python in the chat

A Python code block in an answer has a **Run** button. The code runs in the
person's browser (Pyodide, in a sandboxed frame with no network), never on the
server. oc8 serves the Pyodide files itself from `/pyodide/`; the browser
downloads them on the first Run only (about 12 MB for Python, plus about 16 MB
the first time code imports numpy, pandas or matplotlib).

The files (Pyodide 0.29.5, 18 files, about 28 MB) are **not in git**. The
frontend image build fetches them from the official Pyodide release on
cdn.jsdelivr.net and checks each one against the SHA-256 pinned in
`frontend/scripts/vendor-pyodide.mjs`; `npm run build` and `npm run dev` do the
same through `prebuild`/`predev`. Files already in `frontend/public/pyodide/`
are verified and reused, nothing is downloaded then.

**Air-gapped installs:** on a machine with internet access run
`npm run vendor:pyodide` (or `node scripts/vendor-pyodide.mjs`) in
`frontend/`, copy the resulting `frontend/public/pyodide/` folder into the
same place in the build context of the offline machine, and build the image
there. `node scripts/vendor-pyodide.mjs --check` verifies a copied folder.

**Turning it off:** an admin turning **Allow scripts in previews** off hides Run
as well. To ship an image without Python at all, build it with
`--build-arg OC8_SKIP_PYODIDE=1` (or set `OC8_SKIP_PYODIDE=1` for
`npm run build`) and leave the folder out of the build context; Run then says
"Python is not installed on this server."

To move to another Pyodide release, change the pinned version and SHA-256
values in the script and run it.

Known limits: the sandbox is tested in Chromium and Firefox; Safari (WebKit)
is untested, in particular whether a worker started from a `blob:` URL inside
the sandboxed frame inherits the frame's no-network policy. Memory is the
browser's: code that allocates without bound can crash the browser tab (it
cannot reach anything outside it). Each Run starts a fresh Python, so nothing
from one run (variables, imported modules, mounted files) is left for the
next.

## Dictation and reading answers aloud

The chat can turn a person's dictation into text and read answers aloud when
an admin adds speech models (Models: a model with the capability *Speech to
text* or *Text to speech*) and picks them under Settings → Speech. Only
OpenAI and OpenAI-compatible providers can serve speech
(`/audio/transcriptions`, `/audio/speech`). Reading an answer with
restricted content aloud requires a read-aloud model whose locality is
*local* (a speech server you run yourself); dictation is the person's own
words and goes to the dictation model in any chat. The self-hosted Whisper
(see *Local transcription (Whisper)*) is a dictation model that needs no key.
Recorded dictation and messenger voice messages are not stored; an audio file
attached to a chat is stored like any attachment, and its transcript becomes
the file's text.

Speech cost shows 0 (usage is recorded in platform units -- seconds and
characters -- not tokens). Spend is bounded per member per day: dictation
minutes and read-aloud characters, set in Settings → Speech (defaults 60
minutes and 200 000 characters; 0 switches the feature off for members).
Dictation minutes are charged by the duration the transcriber reports.
Before the call a reservation is taken: the duration the recording's own
header states (WAV, MP4/M4A, FLAC, MP3, Ogg Opus, WebM) when it holds
together -- never less than the size at the format's highest plausible
bitrate -- else the size at 16 kbit/s, and never less than a duration the
messaging platform reports. After the call the reservation is settled to the
reported duration: a shorter recording gets the difference back, a longer one
is charged the rest. A transcriber that reports no duration is charged the
largest of the size at 16 kbit/s, the header's and the platform's duration.
One transcription per member runs at a time (a second is refused until the
first is done; the slot is a Redis key that expires after 330 s if a worker
dies, and Redis being unreachable refuses dictation), so a recording whose header claims less than it holds
overshoots the day by at most one recording; a transcription whose reported
duration is more than 10x its reservation is audited as
`<origin>.audio.allowance_overshoot` (origin `chat`, `channel` or
`attachment`).

A credit is booked at its reservation's timestamp -- up to a few minutes in
the past -- so it counts on the day it was reserved; charges and tokens are
booked when they are made. In the usage export a credit is a row with a
negative `platformUnits`; totals per day stay non-negative. One recording is
at most 25 MB.

Voice messages sent to a messenger channel are transcribed by the `worker`
service in the background (stream `oc8:channel-voice:stream`); the webhook
answers the platform at once. Each worker process takes one voice message at
a time by default, and one can take up to five minutes, so others wait behind
it. Run more worker replicas, or set `OC8_VOICE_WORKER_CONCURRENCY` (default
1) to let one process take several at once (in `.env` for Docker Compose,
under `oc8.extraEnv` for Helm). The setting governs both streams the worker
transcribes: messenger voice messages (`oc8:channel-voice:stream`) and audio
files uploaded to a chat (`oc8:attachment-audio:stream`), each with that many
consumers. A member still has one transcription at a time: a second voice
message from the same person while the first is being transcribed is refused
with "send it again".

An audio file whose transcription job was lost (a crash between the upload
and its queueing, a Redis restart without persistence) is marked failed by
the worker's housekeeping once it has been transcribing for an hour; its chip
stops asking after ten minutes and says to reload later.

## Decision models

A decision model does not write text. It answers typed questions about a
piece of text -- yes/no, one of a few options, or a level on a scale -- with
a confidence, in well under a second and for a fraction of an LLM call.
oc8 uses one for two things today: trigger conditions ("Only start if …",
[Agents](user/ui/agents.md#trigger-conditions)) and, once an admin trusts it, the
complexity estimate of *Auto* models. What people see is in
[Decision models](user/decision-models.md).

An organisation adds one under **Models → Add provider**:

- **TypeSafe Jev (decision model)** -- a cloud service. It needs the
  organisation's own TypeSafe API key; there is no platform-wide key. The
  address is always `https://api.typesafe.ai`, whatever is stored, so the key
  is never sent anywhere else.
- **Self-hosted decision model (Laya)** -- a server you run that speaks Jev's
  API, such as Laya (`laya-serve`). It needs the server URL; the API key is
  optional. oc8 sends it at most 2 000 characters (Laya reads 512 tokens);
  a longer text is shortened in the middle, and its answers are then always
  checked by an LLM (see the cascade below). Other decision models get up
  to 32 000 characters.

At most one decision model is the one used for decisions (**Use this model
for decisions** on the model). **Add provider** ticks it for a new decision
model when the organisation has none in use yet; the model form
(**New model**) never ticks it by itself. A decision
model is never offered for chats, agents, Oscar or the Auto tiers.
Without one, nothing changes: a trigger condition is answered by the
trigger's agent's model, and Auto keeps its keyword rules.

**The cascade.** Every answer has a confidence. Below the threshold -- 0.8
by default -- the question is asked again of an LLM (the agent's model), and
the LLM's answer counts. Text cut to fit the decision model always goes to
the LLM. Auto never asks an LLM: there an unsure answer means the keyword
rules decide. A threshold per purpose (`trigger.precondition`,
`router.complexity`, 0.5–0.99) is set by an org admin (`model:manage`) under
**Models → Decision thresholds**, or through
`GET`/`PUT /api/v1/settings/decision-thresholds`. It is stored in the
organisation's settings under `decision_thresholds`, and each change writes an
`organization.settings.updated` audit event.

**Cloud or local.** A decision model is *cloud* unless an org admin marks it
*local* on the model (Models can be managed by org admins only; the change is
in the audit log and the locality shows on the model). Restricted content
never goes to a cloud decision model: a local one answers, else a local LLM,
else nobody -- and then the trigger's run starts (a condition fails open)
and Auto uses its keyword rules. A trigger condition of an agent on a local
model (Ollama, or the default model when that is local) counts as restricted
too: the event's summary stays on your network like the run's task text, so
a local decision model or the local LLM judges it, and without either the
condition is not checked and the run starts. *Local* counts only when both hold, checked
when the model is saved and again on every call, and the call goes to the
address that was checked:

1. the server's host name or address is listed in
   `OC8_DECISION_LOCAL_ENDPOINTS`, which you set as the platform operator;
2. every address the name resolves to is loopback or private (`127.0.0.0/8`,
   `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `::1`, `fc00::/7`).

CGNAT and tailnet addresses (`100.64.0.0/10`, which Tailscale uses) never
count as local, nor do the cloud metadata addresses. List dedicated decision
servers -- an exact host name or a `/32` -- not a whole office network:
everything you list is an address any org admin can point a "local" model
at. An organisation sees a generic error, never the address or what it
resolved to. `OC8_OUTBOUND_ALLOWED_PRIVATE` never makes a model local; a
self-hosted server left *cloud* on a private address needs to be listed
there like any other internal target. A verified-local decision model needs
no key under strict BYOK, like Ollama.

**Data.** What a decision model reads: for a trigger condition, the
condition and the event's summary (the same description of the event the
run gets, never the full payload); for Auto, the person's message in that
turn. TypeSafe, like most cloud model providers, is a US company: before an
organisation in the EU adds it, check its terms, where it processes data and
your transfer basis, as for any US-hosted LLM. A self-hosted model keeps the
text on your network. oc8 keeps none of that text in its audit log: every
call writes one audit event (`decision`) with the purpose, the question ids
and kinds, the answers with their confidence, which model answered and
whether the LLM stepped in. Usage is metered and budgeted like any model
(input tokens only; decision providers do not bill output). The LLM step
answers through one tool call, forced (`tool_choice`) on OpenAI (Chat
Completions and the Responses API), OpenAI-style servers and Anthropic
(unless thinking is on), and asked for by the prompt only on Ollama and the
ChatGPT subscription. An LLM answer without that call counts as
no answer; it is marked `llm_no_tool_call` in the `decision` audit event and
logged as one `decision_llm_no_tool_call` line with the provider and model,
so its rate can be counted. A server that refuses `tool_choice` (its error
names the parameter, or says it is unsupported) is asked again without it.

| Variable | Meaning |
| --- | --- |
| `OC8_DECISION_LOCAL_ENDPOINTS` | Self-hosted decision servers approved as local: comma-separated CIDRs and/or exact host names, as in `OC8_OUTBOUND_ALLOWED_PRIVATE`. Default empty: no decision model is local. |
| `OC8_DECISION_MAX_CONCURRENCY` | Decision checks (trigger conditions and Auto's estimate) that may run at once, per process. Default `4` (1–64). A trigger-condition check can hold up to two database connections while it runs (its own and, when the LLM steps in, the LLM's); Auto's estimate runs on the turn's own connection; its usage and audit event are written afterwards by a background task with a short connection of its own, which the turn does not wait for and which holds no slot. Events of a poll or a push wait for a free slot up to that poll's or push's budget; only a single event checked on its own (`precondition_holds`) gives up after 2 s. Either way, what finds no slot starts its run unchecked. Auto never waits: with no free slot the keyword rules decide. |
| `OC8_DECISION_POLL_BUDGET_S` | Seconds one poll of an event source may spend checking its events' conditions. Default `30` (up to 300). |
| `OC8_DECISION_PUSH_BUDGET_S` | The same for one pushed delivery (a capa webhook such as Teams), kept short because the sender waits. Default `5` (up to 60). |

Helm: `oc8.decision.localEndpoints`, `oc8.decision.maxConcurrency`,
`oc8.decision.pollBudgetSeconds` and `oc8.decision.pushBudgetSeconds`
(unset keeps the defaults).

What is not checked when a budget runs out starts its run unchecked: a
condition only ever filters, it never holds an event back or drops it. One
decision call waits at most 20 s for the network, the LLM included; its
database work is not counted.

**Known gaps.**

- When the 20 s or a screening budget cuts off the LLM step of a decision,
  the tokens it used so far are not metered, and the audit events it wrote
  are rolled back.
- A condition cut off by a poll's or push's screening budget writes no
  `decision` audit event; the run simply starts.
- The Jev and Laya adapters follow TypeSafe's published API description and
  Laya's README. They have not been run against the live services yet, so
  three things are unconfirmed: how Jev's confidence for a score answer
  relates to the level it picks, whether every answer carries per-option
  probabilities (without them the cascade uses the per-question confidence
  alone), and how calls are billed (oc8 meters the input tokens the
  provider reports, or estimates them). Compare oc8's usage with the
  provider's invoice when you start.
- A pushed trigger updates its last-message time on every trigger that is
  ready for the event, also on one whose condition skipped it.
- A decision-model call that Auto cuts off at its cap (4 s, 1.5 s while
  comparing) is audited as timed out but not metered.
- Auto's cap (4 s, 1.5 s while comparing) bounds the network call only. The
  database reads before it (the decision model, its key, address and
  budget) run on the turn's own connection and are not counted, so a slow
  database still slows the turn.
- Auto writes a decision's usage and audit event in the background. On
  shutdown oc8 waits up to 5 s for those writes; what has not committed by
  then is lost. At most 30 such writes wait at once (twice the database
  pool). While that many wait, Auto does not ask the decision model and its
  keyword rules decide, so no provider call goes unrecorded; a write that
  still finds the backlog full is done before the turn goes on.

## MCP sessions

An agent reaches a connected system (Odoo, Slack, Microsoft 365, …) through
an MCP server: a bridge process oc8 starts (stdio) or a remote server it
calls over HTTP. Opening a session -- starting the bridge and its handshake --
can take seconds; the call itself often takes tens of milliseconds. oc8
therefore keeps sessions open between calls, per backend process.

**One session, one identity.** A session belongs to one connection and one
identity: the person it acts for, the agent's department and the access
right (read or change), plus the environment it was started with (login,
secret, token). It never serves another identity, even when the login bytes
are the same. Every login kind is kept this way: a saved organisation login,
a person's own login, an OAuth connection (app or personal) and the older
connection logins. Only a bridge started without any account, just to list
its tools, is closed after use. The access decision is still made for every
call: a revoked access, seat or login is refused on the next call although
its session is warm. A rotated secret or a refreshed OAuth token starts a
new session on the first call that receives it, and the old one closes then,
or as soon as its call in flight returns. Deleting or revoking a login
(a person's or the organisation's) closes, once the delete is committed,
every session started with it, whoever it acted for, and its owner's
sessions; removing a member closes the sessions acting for them. Editing
or deleting a connection closes all of its sessions once the change is
committed.

**How long a session lives.** A session nobody used for
`OC8_MCP_SESSION_IDLE_S` is closed, by the next call of its key or by the
pool's sweep, which runs at least once a minute. Above `OC8_MCP_SESSIONS_MAX` the least
recently used idle sessions are closed; a session in a call never is, so a
burst may overshoot until its calls return. A session idle for 30 s is
pinged before it is used again; a dead one is replaced.

**Parallel calls.** One step's reads run side by side. How many calls one
connection and identity may have in flight is an adaptive limit: it starts
at `OC8_MCP_LIMIT_INITIAL` (2), grows by one per round of successful calls up
to `OC8_MCP_LIMIT_MAX` (16), and halves when the far system throttles (HTTP
429 or 503, a `Retry-After`, a rate-limit message, a timeout or a latency
spike). A `Retry-After` is honoured for at most 60 s. A throttled read is
retried up to 2 times; a write is never retried, nor is a call that timed
out. The limit lowered by a timeout is forgotten once the last session of
that connection and identity is closed. The calls in flight are spread over
up to `OC8_MCP_SESSIONS_PER_LOGIN` sessions per key, and each session takes
as many calls at once as its capa declares in `concurrent_calls` in
`tool_pack.toml` (default 1, at most 16; declare more only for a server that
shares no unsafe client or state between calls). A connection that starts
another server than the capa declares, such as a launch set by hand, takes 1.
Of the bundled capas, `discord`, `google_workspace`, `microsoft365`,
`moodle`, `odoo_mcp`, `slack`, `teams`, `whatsapp` and `wordpress` set 4; `email` and the external bridges
keep 1.

**Warm-up.** When a run resumes (after an approval, a question or a pause),
its first step opens the sessions its connections need in the background,
so the first tool call finds them open. A fresh run's first step does not
warm up: it lists the tools, which opens and keeps the same sessions on the
way. Thanks to reuse across runs, that listing is usually warm too.

**Memory.** Every stdio bridge session is one process, so size
`OC8_MCP_SESSIONS_MAX` to the container's memory: measure one bridge of
each capa you use and multiply. `OC8_MCP_SESSIONS_PER_TENANT` caps the sessions of one
organisation in the same way, so one busy tenant cannot push out everybody
else's; it is off (equal to the global cap) unless set, and the SaaS edition
sets it per plan. Sessions of evaluation runs count toward the caps too: a
burst of evaluations can fill them for `OC8_MCP_SESSION_IDLE_S`.

| Variable | Meaning |
| --- | --- |
| `OC8_MCP_SESSIONS_PER_LOGIN` | Sessions one key (connection, person, department, right) may hold at once. Default `5` (1–32). |
| `OC8_MCP_SESSION_IDLE_S` | Seconds an unused session stays open. Default `300` (up to 3600). |
| `OC8_MCP_SESSIONS_MAX` | Sessions the pool keeps open in one process. Default `64` (1–1024). |
| `OC8_MCP_SESSIONS_PER_TENANT` | Sessions one organisation may hold in one process. Default unset: the same as `OC8_MCP_SESSIONS_MAX`, so off (1–1024). |
| `OC8_MCP_LIMIT_INITIAL` | Calls in flight one connection and identity start with. Default `2` (1–64). |
| `OC8_MCP_LIMIT_MAX` | The most calls in flight one connection and identity may reach; also the most reads one agent step starts at once. Default `16` (1–64). |

Helm: `oc8.mcp.sessionsPerLogin`, `oc8.mcp.sessionIdleSeconds`,
`oc8.mcp.sessionsMax`, `oc8.mcp.sessionsPerTenant`, `oc8.mcp.limitInitial`
and `oc8.mcp.limitMax` (unset keeps the defaults).

**Where a call's time went.** Each tool call in a run's Live log shows its
time in six phases: `prepare`, `access` (the access decision and launch
environment), `guards` (record reads, guardrails, approvals, usage hold),
`session` (reused, opened or waited for), `call` (the MCP request) and
`after`. OpenTelemetry metrics:

- `oc8.tool.call.duration{phase,path}` (ms), `path` is `isolated` or
  `gateway`. `access` and `session` are 0 for tools that are not MCP calls.
  The gateway meters only calls the server answered, and its `prepare`
  includes resolving the tool's version and connection.
- `oc8.mcp.session.open{transport}` (handshake time, ms) and
  `oc8.mcp.session.reuse{transport}` (calls on an already open session).
- `oc8.mcp.limit` (the adaptive limit at a call's start),
  `oc8.mcp.throttled{kind}` and `oc8.mcp.retries`.

## Letting people connect their Microsoft or Google account

On the Connections page each person can connect their own Microsoft or Google
account, so agents act in their name ("in the user's context"). For that, the
deployment needs an app registered with the provider:

1. Register an app (Microsoft Entra ID: a multi-tenant app registration with a
   client secret; Google: an OAuth client of type "Web application").
2. Add the redirect URI `<OC8_OAUTH_REDIRECT_BASE_URL>/api/v1/oauth/microsoft/callback`
   (Google: `.../oauth/google/callback`). `OC8_OAUTH_REDIRECT_BASE_URL` is the
   address browsers reach this stack at, e.g. `https://oc8.example.com`.
3. Put the client into `.env` and restart the stack:

   ```
   OC8_OAUTH_REDIRECT_BASE_URL=https://oc8.example.com
   OC8_FRONTEND_BASE_URL=https://oc8.example.com
   OC8_MICROSOFT_OAUTH_CLIENT_ID=...
   OC8_MICROSOFT_OAUTH_CLIENT_SECRET=...
   OC8_GOOGLE_OAUTH_CLIENT_ID=...
   OC8_GOOGLE_OAUTH_CLIENT_SECRET=...
   ```

Without these, connecting works only for an organisation that stored its own
OAuth app credentials; everybody else is told that no client is configured.
`OC8_GOOGLE_FULL_SCOPES=true` asks Google for the full Gmail and Drive scopes;
those are restricted and need Google's security assessment of your app first.

A passphrase-protected backup export contains every connection's tokens and
logins, including people's personal ones, so whoever may export and restore
backups holds them too. Treat the passphrase and the archive like the
connections themselves.

## Operating notes

- **Logs:** `docker compose logs -f backend` (or `worker`, `scheduler`, …).
  The backend logs method, path and status of each request, without the query
  string, which can hold what somebody searched for or a session token, and without
  the token of a webhook. The bundled Caddy does the same in the line it writes for
  a request it cannot pass on.
  - **An ingress or a proxy of your own keeps its own log**, usually with the query
    string and the webhook's token. In nginx, log `$uri` in place of `$request`:
    `log_format oc8 '$remote_addr "$request_method $uri" $status';` with
    `access_log /var/log/nginx/access.log oc8;` (ingress-nginx: `log-format-upstream`
    in its ConfigMap). A webhook's token stays in `$uri`, and nginx's error log always
    has the full request: treat both as secret.
  - **Logs written before this update hold session tokens and webhook tokens.** Delete
    them, also where they are shipped to, and renew the webhooks' addresses if others
    could read them.
- **Backup and restore:** follow [the pilot backup/restore runbook](PILOT_BACKUP_RESTORE.md)
  and rehearse it before inviting pilot users.
- **Reset data:** `docker compose down -v` drops the Postgres volume; the next
  `up` migrates a fresh, empty instance (or re-seeds, with `OC8_SEED_ON_START=true`
  under the dev override). Omit `-v` to keep data across restarts.
- **Update to new code:** `git pull && docker compose up -d --build`. The
  `migrate` service applies any new revisions before the app restarts.
  If you upgrade from a release whose MinIO ran as root, the bundled
  `minio-perms` service hands the existing `oc8-miniodata` volume to the MinIO
  user (uid 65532) on the next `up`, so no manual `chown` is needed.
- **Upgrading to 0.92.0:** everybody who may use Oscar can link a messenger, and has one
  lasting conversation with him on the web and on the phone. He works with a person's own
  logins, and what he changes there needs that person's yes, also by phone. The guide is
  [Oscar](user/ui/oscar.md). **Six migrations** (0203 to 0208; 0207 changes data), no new
  environment variables you have to set, Helm chart 0.41.0. Capas: `telegram_approvals`
  1.6.0, `teams_approvals` 1.2.0, `whatsapp_approvals` 1.5.0, `nanoclaw_runtime` 0.1.5.

  **What you have to do**

  - **Update the app, the workers, the runtime provisioner and the capas tree together.**
    The capas are not in the image. The new messenger capas on an older app send nothing and
    only log it. The nanoclaw capa 0.1.5 needs an app and a provisioner of 0.92.0: with an
    older provisioner its runs fail.
  - **Stop everything before the migration, the backend as much as the workers**, not as a
    rolling update. oc8 is away until the new version has started. Whatever of 0.91.5 still
    runs beside it does not know that a permission or a note has an end, can delete
    somebody's main conversation, and saves notes without the mark that 0207 sets.
    - **Compose:**
      1. `docker compose stop backend worker ingestion-worker scheduler runtime-provisioner`
      2. Back up the database ([backup and restore](BACKUP_RESTORE.md)).
      3. Update as usual, app **and** `capas/`.
    - **Helm** (release and namespace `oc8`):
      1. `kubectl -n oc8 scale --replicas=0 deploy/oc8-backend deploy/oc8-worker
         deploy/oc8-ingestion-worker deploy/oc8-scheduler`
      2. Wait until these pods are gone.
      3. Back up the database.
      4. Put the new capas tree in place, then `helm upgrade`. The new backend pod migrates
         before it starts, and the others wait for it.
      5. Check that all four are back with as many pods as before, and scale up those that
         are not.
  - **Make a new export of each organisation afterwards.** An export made in oc8 before the
    upgrade cannot be restored after it, because a restore takes only an archive of its own
    database version. For the way back keep the backup of the database.
  - **Decide what may be shown on each messenger.** A channel left at *public* sends only
    hints, and a hint cannot be approved on the phone. Set *Highest allowed confidentiality*
    in the setup of the capa:
    - **internal** at least, to decide cards of departments there;
    - **confidential**, to decide cards for one's own logins there, and to read answers that
      rest on business data, on one's own logins or on confidential knowledge.
    - A card counts as sensitive as what was read for it, so one of a department can need
      *confidential* too. Restricted content is never sent, whatever the setting, and no
      longer on approval cards either.
    - A channel keeps its present setting. The form does not show it: it says "Please
      choose" when you next save it. **Settings → Oscar → Oscar on messengers** shows which
      channel sends text and which only hints.
  - **People whose role comes only from the sign-in** have to open oc8 once in the browser.
    Until then they are refused on messengers; afterwards the role counts there for 30 days
    after their last visit. It does not decide cards of departments by phone: that needs a
    role given in oc8, a seat in the department or **All departments**. This holds for
    administrators too.
  - **Look through Settings → Oscar → Decide in every department since linking a messenger.**
    Before 0.92.0 linking gave this right. It no longer does, but whoever got it still has
    it: **Take back** ends it, and the link stays. The list is missing when there is nobody.
  - **If a system is not to be used with people's own logins**, block it under **Settings →
    Oscar → Blocked systems**. Without a block Oscar may use every login of their own that
    people have connected, for them alone.
  - **If you have restricted knowledge**, set up a local chat model and a local embedding
    model. See "Restricted content" below.
  - **If you run the provisioner yourself**, not with the shipped Compose file:
    - The session root (`OC8_RUNTIME_SESSION_ROOT`) must be mounted in it at the same path as
      on the host; read-only is enough. Without it the provisioner starts and logs an error,
      but refuses every sandbox that mounts a run's folder, those of nanoclaw among them.
    - It now reads the names the runtime uses: `OC8_NANOCLAW_RUNNER_SRC`,
      `OC8_NANOCLAW_SKILLS_SRC`, `OC8_NANOCLAW_BRIDGE_SRC`. The former ones
      (`OC8_NANOCLAW_RUNNER_ROOT`, `OC8_NANOCLAW_SKILLS_ROOT`, `OC8_NANOCLAW_BRIDGE_PATH`)
      still work. If both are set to different paths it does not start: remove the former.

  **While it migrates**

  - 0203 to 0206 and 0208 add columns, two checks and three indexes. The two indexes on
    large tables (the audit log and the passages of the knowledge) are built without holding
    up writers.
    The rest needs its tables for itself: 0203 reads `chat_session` and 0205
    `memory_record` once in full. With the app stopped nobody notices. If one of them does
    not get its lock within five seconds, it stops: run the upgrade again, that is safe.
  - **0207 changes data.** It marks the older notes of agents' runs with restricted content,
    a hundred at a time, so that they are recalled only on a local model from now on. With
    20,000 runs and 20,000 notes this took about 5 seconds. If it stops with "notes are held
    by work that goes on", somebody held some of these notes for more than 60 seconds: all
    others are done, and it is safe to run again once that work is over.
  - 0208 notes which run wrote a notice. Messages of agents from before, or from a worker of
    0.91.5 that still runs, do not say it: they stay out of the notifications while any system
    is blocked.
  - **Compose:** if `migrate` failed, run `docker compose up -d` again.
  - **Helm with more than one backend pod:** the pods migrate at the same time. The init
    container `migrate` of one of them can then fail ("expected to match one row when
    updating"), starts again by itself and passes. That is normal and does no harm.

  **What people will notice**

  - Oscar has one main conversation for the web and the phone. It starts empty. Older chats
    stay in the list, and older follow-ups stay in their chat.
  - Notices and approvals arrive on **one** messenger: the one chosen in the profile, else the
    one last used. If it cannot be reached, no other is tried.
  - A yes on the phone counts only for exactly what the message showed. If the request has
    changed since, nothing is approved and it is shown again. **Buttons sent before the
    upgrade can only reject**: whoever taps **Approve** there gets the request anew. Such
    messages can also stay open on the phone after somebody decided in oc8.
  - On the web, too, the card of a change on somebody's own login shows every value it would
    send. Such cards are listed under *Approvals* and in Oscar's work panel for members without
    a department as well, and an open chat shows what was decided on the phone.
  - A request whose time is over can only be rejected, in oc8 too.
  - A permission for Oscar to use a login of the organisation ends after 24 hours in the main
    conversation. In other chats it lasts as long as the chat, as before.
  - More hints instead of answers are possible on messengers, above all after older notes that
    do not say what they rest on. Once an answer in the main conversation has read something
    confidential, those after it count as confidential as well, on the web and on the phone.
    On a channel set to *internal* they arrive as hints from then on.
  - Changes of the setup that Oscar proposed before 0.92.0 and nobody has applied are no
    longer listed. Have them proposed again; only the person in whose chat it was sees and
    applies them now. The same goes for requests for a new agent or dashboard that oc8 now
    refuses because a part of them was not on the card.
  - A follow-up may have to be planned again before it uses somebody's own login: when Oscar
    was changed since, or when it was never confirmed.
  - On WhatsApp oc8 may write freely only within 24 hours after the person last wrote. If it
    knows that this time is over, it sends the template `oc8_approval_waiting`, which must be
    approved in your Meta account and says only that something waits. Without the template the
    request waits in oc8. For links from before the upgrade it does not know the time yet,
    and tries.
  - A model is told which words are the person's own. A file, a web page, a tool's answer or an
    earlier message that imitates that mark, or copies it from another conversation, loses
    it: there it reads `[a tag, quoted]` or `[a heading, quoted]`.
  - A request for approval always names the system the change goes to. For a tool that is not
    there, or whose system is blocked, no request is opened any more.
  - While a change waits for its card, Oscar answers what is written meanwhile and opens no
    second card for the same change, also if he writes it a little differently (`7` for `"7"`,
    other spaces or formatting). In other words, or with one more field, also one that is only
    cleared, it is another change and gets a card of its own. Once it was carried out or refused he may ask for it again.
    **Each yes is carried out, once**, also when the same change was made before in the
    conversation (Monday, Tuesday, Monday again). Until now the third one was approved and
    not made. This holds for every agent. Where an **Always allow** rule gives the yes, the
    same change is made once per answer, however often the model asks for it.
  - Oscar searches the web only on a message sent in the browser with **Web** switched on,
    never by phone or in a follow-up. He now says so and plans no follow-up that would have
    to search.
  - When Oscar asks for the web, the message shows the search words or the whole address, on a
    channel set to *confidential* or higher. One that holds a password or key is shown without
    it and is approved in oc8.
  - After a restore of an organisation's export, requests that were open in it come back as
    expired, and work that was under way as ended. A schedule whose time has passed since
    runs once, right after the restore.
  - Such a restore leaves out what somebody has ended or taken back since the export:
    messenger links, own logins, "always allow" answers, shares and grants. Members who are
    there keep the password and second factor they have today. **Members who were removed
    since the export are back in the organisation**: the page says so before, and the result
    names them. On a new installation everything comes along. More is in
    [backup and restore](BACKUP_RESTORE.md).
  - When a member is removed, their main conversation is deleted. Their other chats stay in
    the database, as before.
  - A removed member who is still signed in is refused at once, no longer only when their
    token ends; so is, after a restore, every sign-in whose address now means somebody else.
    When an administrator changes somebody's sign-in address, that person signs in again with
    it on every device. Whoever changes their own may have to sign in again where oc8 is open;
    devices that keep them signed in go on.
  - **Everybody signs in once after the upgrade.** Who had oc8 remember the device does not
    notice. This does not concern an identity provider of your own (OIDC).
    With an identity provider of your own (OIDC), remove people there as well: a token it
    issues after the removal lets them in as a new member, as before.
  - With nanoclaw, a message the agent sends while it works now stands before its closing
    answer, and a turn that ends without text can take up to 10 seconds longer. Final answers
    that used to be missing arrive. A run whose model call fails ends as failed.
  - **Output of commands in a sandbox is complete.** Until now it could, rarely and under
    load, come back empty or without its beginning. The correction is in the app and in the
    provisioner. With a Docker host reached over `ssh://` the output of a short command can still be
    incomplete.

  **Restricted content** reaches only local models, also later in the same chat, in a summary,
  in the name of a chat, when it is read aloud, and with nanoclaw, Codex, Claude Code and
  OpenCode. On another model there is a placeholder in its place in a chat. A search of the
  knowledge there says that there is nothing about it, and not that something is held back;
  only of what somebody pinned to the chat themselves does it say that it needs a local model.
  From this follows:

  - Without a local embedding model such a run finds knowledge and notes by words only. Its
    question is not sent to an external index.
  - Notes of such runs are no longer recalled by agents on a cloud model. 0207 marks the older
    ones, now and then one too many. A note whose run was deleted cannot be told and stays as
    it was.
  - A repeated follow-up that rests on restricted content, in a chat on a cloud model, says so
    once and then rests until the chat has a local model. A single one is not carried out and
    says why.

  **If you use the API**

  - `POST /members` with somebody who is a member already sends a new invitation only with
    `"invite": true`, or when the request changes nothing. For a new person `"invite": false`
    is refused (422) where an external service invites.
  - A yes to a request whose time is over is refused (409). A no is still taken.
  - The main conversation cannot be deleted, renamed, pinned or moved (409).
  - `/copilot/notes`: a note that holds a password or key is refused (422).

  **Capas of your own or of a third party**

  - A messenger channel offers **Approve** only once it meets the rules in
    [plugin types](developer/plugin-types.md#an-approval-channel-shows-what-is-approved).
    Until then people can reject there and approve in oc8.
  - A runtime that mounts a run's folder has to follow the rules in
    [plugin types](developer/plugin-types.md#a-runtime-mounts-only-the-folder-of-its-run),
    and what it hands in from there is limited.

  **Going back to 0.91.5:** stop the app first, run `alembic downgrade 0202` with the code of
  0.92.0, which takes back 0208 to 0203, then start 0.91.5 with **its** capas tree and
  provisioner. Without the downgrade the migration of 0.91.5 stops at a revision it does not
  know.

  - **Compose:**
    1. `docker compose stop backend worker ingestion-worker scheduler runtime-provisioner`
    2. `docker compose run --rm migrate alembic downgrade 0202`
    3. Check out 0.91.5, app **and** `capas/`, then `docker compose up -d --build`
  - **Helm:** as in "Going back to 0.90.0" below, with `0202`, and with the capas tree, the
    chart and the images of 0.91.5.
  - **What is lost:** titles, kinds and ends of notes, so **notes that had expired are used
    again**: delete those first that must not come back. Also the chosen messenger, time
    zones, the dates of the last visit and which run wrote a notice (0208). Permissions with
    an end are withdrawn.
  - **What stays:** main conversations, as ordinary chats. The marks of 0207, by which 0.91.5
    goes too: those notes stay away from cloud models.
  - **Blocked systems do not hold in 0.91.5**, which knows no blocks: people's own logins for
    them can be used again, and what was hidden is shown. An export made on 0.92.0 cannot be
    restored there.
- **Upgrading to 0.91.5:** an agent works through the connections and logins of its own
  department. A connection chosen for an agent, or as a department's default, must now be the
  department's own, a shared one without a login, or a login that is set up for it. Another
  department's can be chosen only by somebody who manages the organisation's integrations
  (`integration:manage`), and a person's own login by nobody. This holds wherever such a
  choice is saved: the agent's and the department's settings, a hire, the restore of an older
  version and what Oscar proposes. Templates bring no login. A connection whose login is
  deleted or belongs to a person is no longer used by a run. Recommended for everybody with
  more than one department. No migration, no new environment variables, Helm chart 0.40.5.
  - What was chosen before keeps working, because sharing a connection between departments may
    be meant. **Look through it once:** `oc8 foreign-connections` lists, by name, every agent
    and every department default set to a connection its department does not have (`--tenant`
    for one organisation; it changes nothing). Where it is not meant, choose another
    connection in the agent's or the department's settings and publish the agent.
  - An agent whose chosen login was deleted, or is a person's own, loses that system until
    another one is chosen. The same command lists these too, the department's own connections
    included, and says for each find whether it keeps working.
  - The command comes with this version, so run it right after the upgrade, and again when you
    have changed something. A worker logs one line per organisation with the two counts when
    it starts.
  - Restart the workers with the app: they run the agents. A rolling update is fine; the
    capas are unchanged.
- **Upgrading to 0.91.4:** an approval of one of oc8's own tools (handing a task to another
  agent, writing a file, fetching a web page) or of a tool an edition adds now covers one
  call in the in-process runtime too, as it already did for the tools of a connection and in
  the isolated runtime. An identical call after it asks again. And a run that goes on after
  an approval is told to carry out only what is still open; until now it was told every
  approved action of the run again, in every runtime. Recommended for everybody who works
  with approvals, above all where agents run in-process with the basic setting "Careful",
  which asks before such calls: agents set to "Standard (in-process)", every agent without a
  runtime of its own where `OC8_AGENT_ISOLATION` (`oc8.agentIsolation` in the Helm chart) is
  off, and Oscar. No migration, no new environment variables, Helm chart 0.40.4.
  - Restart the workers with the app: they run the agents. A rolling update is fine, and runs
    that wait for an approval go on after it. What a run already did on an approval under
    0.91.3 was not recorded for oc8's own tools, so such a run may do it once more.
  - If you use the nanoclaw runtime, update the capas tree as well: it is told what is still
    open with the nanoclaw capa 0.1.4. The other capas are unchanged.
  - Where such a call fails after it was approved, its result now says that the approval is
    used up. That includes a page that cannot be read or that leads to another host: another
    try may ask again.
  - An "Always allow" rule of a person answers the same call at most three times in one run;
    from the fourth on the card waits for the person and says why.
- **Upgrading to 0.91.3:** an approval that a messenger was only sent a hint of, because its
  content is above what the channel is cleared for (`max_classification`), stays a hint when
  it is approved, rejected, expired or cancelled. Until now Telegram and Teams showed its
  content once it was closed. Recommended for everybody who uses one of these two,
  above all with a channel left at its default, `public`. No migration, no new environment
  variables, Helm chart 0.40.3.
  - Restart the workers with the app: they close approvals too. The capas are unchanged, and
    a rolling update is fine.
  - Messages that were already redrawn stay on the messenger as they are. Where that matters,
    delete them there by hand.
- **Upgrading to 0.91.2:** oc8 reads and writes the files of a nanoclaw session, and packs
  the evidence of a finished run, without following links. Recommended for everybody who
  runs agents with the nanoclaw runtime. No migration, no new environment variables, Helm
  chart 0.40.2.
  - **Update the app and the capas tree together**, and restart the workers, which load the
    runtime from it. Part of the correction is in the nanoclaw capa 0.1.3, and the capas are
    not in the image: with the app alone that part is missing. Never update the capas tree
    alone, because the capa 0.1.3 does not load on an older version. A rolling update is fine.
  - A run that is resumed and whose session folder holds a link in place of one of its
    folders now fails instead of starting.
  - If a worker is stopped at the very moment it writes to a session, that run may fail when
    it is resumed ("a write to inbound.db was cut off"). Start it again.
  - A session's database may have 16 MB and one message in it 4 MB; a run beyond that ends as
    failed. An answer the agent wrote but never sent is only looked for in the last 8 MB of
    its transcript, and handed in up to 1 MB.
- **Upgrading to 0.91.1:** what Oscar sends to a messenger goes only to the account its
  member has linked at that moment, and says no more than the channel is cleared for.
  **One migration** (0202: two empty columns, no rows are changed), no new environment
  variables, Helm chart 0.40.1.
  - **Stop the app first, the backend as much as the workers**, in the way shown for
    0.91.0 below, not as a rolling update. Whatever of 0.91.0 still runs beside the new
    version leaves notes that are wrong, and nothing corrects them later:
    - A worker of 0.91.0 that carries out a turn the new backend has accepted does not
      note which confidential or restricted knowledge it read. The turn then counts as
      having read none, and its answers can go to a messenger that is not cleared for them.
    - A worker of 0.91.0 that rewrites the next step of one of Oscar's responsibilities
      leaves the former writer standing beside it, so the new words count as what the
      former turn had read.
  - **Going back to 0.91.0:** stop the app, run `alembic downgrade 0201` with the code of
    0.91.1, then start 0.91.0. The commands are those of
    "Going back to 0.90.0" below, with these numbers.
  - **Expect more hints instead of answers** on channels whose *Highest allowed
    confidentiality* is "internal": answers that rest on data of connected systems, on
    somebody's own login or on confidential knowledge now need "confidential". Raise it in
    the capa's setup if you want them there. Answers, questions and notices that rest on
    restricted or local-only content are never sent any more, also with "restricted";
    approval cards still follow the setting alone. The title of a new or shared dashboard
    is never sent. Chats and agents' notes from
    before the upgrade do not say which knowledge they rest on. Where you have a knowledge
    base or a source marked confidential, restricted or local-only, or a remote index, an
    answer that follows in such a chat or recalls such a note counts as resting on it. An
    older responsibility or follow-up of Oscar's counts as resting on such knowledge too,
    and on all that he had read for that person until its last change. It counts as
    confidential where that cannot be told: a run of his from before 0.88.0 may have
    written it, or the run that opened it is gone. The way out is to close it on
    Oscar's page first (**Activity**, **Done** or **Cancel**), and then to have it opened again in a new chat. If Oscar closes
    it, the chat it is closed in counts as confidential too. See
    [Approval channels](user/governance-and-approvals.md#approval-channels).
  - **A channel capa of your own or of a third party** needs the method `is_direct`, or
    nothing is sent on it any more. The log names it: "has no `is_direct`". The shipped
    ones for Telegram, Teams and WhatsApp have it. See
    [plugin types](developer/plugin-types.md#an-approval-channel-says-which-messages-are-direct).
- **Upgrading to 0.91.0:** members can share a sentence out of their own mails,
  appointments and chats, and can watch entries of the company overview, to be told or
  to have an agent start. The guides are
  [Share a sentence](user/company-overview.md#share-a-sentence) and
  [Watch something](user/company-overview.md#watch-something). **One migration** (0201),
  no new environment variables, no changed capa, Helm chart 0.40.0.
  - **Stop the app first, also the backend.** oc8 is away from then until the new
    version has started, for everybody: plan a time for it. The migration marks what
    agents kept of colleagues' words, so that it is not told to people from outside.
    Whatever of 0.90.0 still runs, the backend as much as the workers, goes on storing
    such things without the mark, and nothing marks them later. It can also hold rows
    the migration needs.
    - **Compose:**
      1. `docker compose stop backend worker ingestion-worker scheduler`
      2. Back up the database ([backup and restore](BACKUP_RESTORE.md)).
      3. Update as usual.
    - **Helm** (release and namespace `oc8`):
      1. `kubectl -n oc8 scale --replicas=0 deploy/oc8-backend deploy/oc8-worker
         deploy/oc8-ingestion-worker deploy/oc8-scheduler`
      2. Wait until these pods are gone.
      3. Back up the database.
      4. `helm upgrade`. The new backend pod migrates before it starts, and the others
         wait for it.
      5. Check that all four are back with as many pods as before, and scale up those
         that are not.
  - **First it marks older work**, a few rows at a time and without locking a table.
    With 200,000 runs this took 45 seconds where a third of them got the mark, and a
    little over a minute where all did. It needs more memory the more runs there are:
    57 MB at 50,000 runs, by estimate about 230 MB at 200,000. The chart sets no limit
    for the init container `migrate`. If your cluster sets one by default, leave room.
  - **Then it changes tables.** Until that is done nobody can write to
    `trigger`, `org_member` and `world_event`, nor read `world_event`, `world_note` and
    `credential`. With a million rows in `world_event` this took about 1.3 seconds; a
    slow disk can need several times that. If it does not get a lock within five
    seconds, it gives up and changes no table: run it again.
  - **If it fails with "rows are held by work that goes on"**, somebody held some of
    these rows for more than a minute. All others are done, and the log names those that
    are left. It is safe to run again. That holds for whatever stops the marking: no table
    was changed by then, so 0.90.0 can also be started again as it is, without a downgrade.
    - **Compose:** `migrate` runs once, and the backend does not start before it went
      well. Run `docker compose up -d` again.
    - **Helm:** the init container `migrate` starts again by itself until the rows are
      free. See `kubectl -n oc8 logs <backend pod> -c migrate`.
    - Two migrations at the same time do no harm: one of them can fail, and the next
      start goes well.
  - **Watch for long transactions afterwards:** one that has written to `world_event` and
    stays open, for any organisation, holds up the watches of all of them until it ends.
    The log of the scheduler then says "watches: nothing is matched". They go on when it is over.
  - **Agents that answer customers** may recall less for them afterwards. What the
    migration cannot find is in
    [data rights](user/data-rights.md#the-14-days-after-the-upgrade).
  - **Going back to 0.90.0:** **stop the app first**, then run `alembic downgrade 0200`
    with the code of 0.91.0, then start 0.90.0. Without the downgrade the migration of
    0.90.0 stops at a revision it does not know. And 0.90.0 would take watches that
    start an agent for ordinary triggers: it would show them to others and put them into
    a backup, and with them what somebody watches.
    - **Compose:**
      1. `docker compose stop backend worker ingestion-worker scheduler`
      2. `docker compose run --rm migrate alembic downgrade 0200`
      3. Check out 0.90.0, then `docker compose up -d --build`
    - **Helm:**
      1. `kubectl -n oc8 scale --replicas=0 deploy/oc8-worker
         deploy/oc8-ingestion-worker deploy/oc8-scheduler`. The backend stays for now, as
         the next command needs its pod, but nobody may reach it:
         `kubectl -n oc8 scale --replicas=0 deploy/oc8-caddy`, or with an Ingress
         instead of Caddy `kubectl -n oc8 delete ingress oc8` (`helm upgrade` makes it
         again). Wait until these pods are gone.
      2. `kubectl -n oc8 exec deploy/oc8-backend -c backend -- alembic downgrade 0200`
      3. At once `kubectl -n oc8 scale --replicas=0 deploy/oc8-backend`: a backend pod
         of 0.91.0 that starts again would upgrade the database again.
      4. `helm upgrade` with chart and images of 0.90.0. Check that all pods are back,
         and scale up those that are not.
    - **What is lost:** all watches with what they found, and their notices. Shared
      sentences stay as ordinary notes, without the words that say where they are from.
      The marks stay.
- **Upgrading to 0.90.0:** members can add their Teams chats beside their own
  appointments and mails, and the company gets a list of who works there. The guides
  are [Teams chats](user/company-overview.md#teams-chats) and
  [Who's who](user/company-overview.md#whos-who). **Two migrations**, no new
  environment variables, Helm chart 0.39.0.
  - **What they lock:** 0199 changes a check on `world_own_entry`, needs that table
    for itself and reads all its rows once. 0200 creates three new, empty tables, and
    holds up changes to `org_member` for a moment. If one does not get its lock within
    five seconds, it gives up and changes nothing: run the upgrade again.
  - **Update the app and the capas tree together** (`microsoft365`).
  - **Nothing is read from Teams** until members sign in to Microsoft again with
    **Teams chats** ticked, or switch it on where their sign-in already allows it.
    The app registration needs the delegated permission `Chat.ReadBasic`
    ([Microsoft 365](MICROSOFT365.md#teams-chats-in-the-company-overview)).
  - **Who's who is off** until an administrator switches it on. To read the people
    from Microsoft, the organisation's app registration needs the application
    permission `User.Read.All`.
  - **Going back to 0.89.0:** **stop the app first**, then run `alembic downgrade
    0198` with the code of 0.90.0, then start 0.89.0. A 0.90.0 that still runs, or
    starts again in between, puts the Teams accounts back, and 0.89.0 then shows
    their members a fault that does not go away.
    - **Compose:**
      1. `docker compose stop backend worker ingestion-worker scheduler`
      2. `docker compose run --rm migrate alembic downgrade 0198`
      3. Check out 0.89.0, app **and** `capas/`, then `docker compose up -d --build`
    - **Helm** (release and namespace `oc8`):
      1. `kubectl -n oc8 scale --replicas=0 deploy/oc8-worker
         deploy/oc8-ingestion-worker deploy/oc8-scheduler`. The backend stays for
         now, as the next command needs its pod, but nobody may reach it:
         `kubectl -n oc8 scale --replicas=0 deploy/oc8-caddy`, or with an Ingress
         instead of Caddy `kubectl -n oc8 delete ingress oc8` (`helm upgrade` makes
         it again). Wait until these pods are gone.
      2. `kubectl -n oc8 exec deploy/oc8-backend -c backend -- alembic downgrade 0198`
      3. At once `kubectl -n oc8 scale --replicas=0 deploy/oc8-backend`: a backend
         pod of 0.90.0 that starts again would upgrade the database again.
      4. Put the capas tree of 0.89.0 in place, then `helm upgrade` with chart and
         images of 0.89.0. Check that all pods are back, and scale up those that
         are not.
    - **What is lost:** the Teams accounts with their stored chats, the typed entries
      of Who's who and who was hidden there. Who's who is switched off. Members'
      mails and appointments stay.
- **Upgrading to 0.89.0:** members see their own appointments and mails beside the
  company overview, and Oscar searches them for their owner. The guide is
  [Your own appointments and mails](user/company-overview.md#your-own-appointments-and-mails).
  **Two migrations** (0197: three new, empty tables; 0198: an index on `agent_run`,
  built without blocking writes, which takes a while with many runs), no new
  environment variables, Helm chart 0.38.0.
  - **Update the app and the capas tree together** (`microsoft365`, `email`, and the
    three messengers).
  - **Nothing is read of accounts connected before the upgrade** until their owner
    switches it on. A personal account connected afterwards is read by itself.
  - **The rows are protected per member in the database** (row-level security), not
    only in the app. Titles and subjects are readable text there, like other content:
    whoever has the database's administrator login can read them.
  - **They are not in an organisation export**, nor is any work that was told of them,
    whichever agent did it: its runs, tasks, questions, approvals and files
    ([backup and restore](BACKUP_RESTORE.md)).
  - **Messengers work in a direct chat only.** A link made in a group no longer
    works, and some links made in Teams must be made again too. The profile page of
    the person says so; nobody is notified.
  - **A capa of your own for a messenger** must say that a message comes from a
    direct chat, or oc8 refuses it ([plugin types](developer/plugin-types.md)).
  - **Caddy restarts once**, as its log no longer keeps tokens. **Delete container
    logs written before this update**: they hold session tokens (see "Logs" above).
  - **Going back to 0.88.0:** run `alembic downgrade 0196` first, with the new
    version still in place, then roll back app **and** capas tree. **Answer or stop
    waiting questions and approvals first**: 0.88.0 does not know that some rest on a
    member's own appointments or mails, and shows them in full to everybody who may
    decide them. What was read of members' accounts is lost. After the next upgrade
    each owner has to switch their accounts on again.
- **Upgrading to 0.88.0:** the company overview gets its pages, notes, and
  tools for Oscar and the agents. The guide is
  [Company overview](user/company-overview.md). **One migration** (0196: one new
  table, `world_note`, empty, and one empty column on `agent_run`), no new
  environment variables, Helm chart 0.37.0.
  - **Stop the workers before you upgrade.** The migration needs the table of
    the runs for itself for a moment, and any open transaction that has read or
    written a run holds it up. It gives up after five seconds
    (`LockNotAvailable`); nothing is changed then, run it again. New queries on
    runs wait as long.
  - **Agents leave no notes in work that goes on from before the upgrade**, for
    instance in a department chat that exists already: oc8 cannot tell whether
    something private was part of it. A new chat is enough.
  - **Update the app and the capas tree together** (`odoo_mcp` 1.17.0): the names
    of fields and statuses on the pages come from the capa.
  - **Where a system is switched on, Oscar and the agents use the overview at
    once**, within the data rights of whoever they work for. For people from
    outside they cannot use it.
  - **Roles you built yourself** need `world:view` to open the pages.
  - **Backups now contain the notes** people and agents write, with their text.
  - **Going back to 0.87.0:** run `alembic downgrade 0195` first, with the new
    version still in place, then roll back app **and** capas tree. **All notes are
    lost.**
- **Upgrading to 0.87.0:** the company overview, a map of the records in
  connected systems (Odoo for now). The guide is
  [Company overview](user/company-overview.md). **Six migrations** (0190 to
  0195: new tables, all empty, then columns and indexes on them; each gives up
  after waiting five seconds for a lock, run it again then), no new environment
  variables, Helm chart 0.36.0.
  - **Nothing is put on the map until an administrator switches a system on.**
    One thing starts with the upgrade: for a connected Odoo, oc8 notes which
    records agents read or change (ids, not content), and once adds the changes
    of the last 90 days. The history on the map is made from these notes. They
    are kept for 24 months (table `world_touch`), also where no system is ever
    switched on.
  - **Update the app and the capas tree together** (`odoo_mcp` 1.16.0). The map
    is read from the capa on disk, so nobody has to click **Update** under
    Capas. If oc8 says a login needs the new version of the capa, click it.
  - **The `scheduler` service reads the systems** for the map. It has to run and
    to reach them.
  - **Links to Odoo records** now have the form `/web#id=...&model=...`, which
    Odoo 16 takes as well. Newer versions forward the browser.
  - **Record links of every capa** are built without a query or fragment in the
    system's base address: `https://erp.example.com/?db=x` becomes
    `https://erp.example.com`. It could hold a key. If your links need such a
    query, they no longer lead to the record.
  - **New rights:** `world:view` (every built-in role for people), `world:correct`
    (administrators and department managers, also heads of departments by their
    seat) and `world:manage` (administrators). A role you built yourself gets
    `world:view` and `world:correct` only if you add them.
  - **A development database** that already ran an earlier state of 0191, or
    was analysed before 0195, has to be made anew.
  - **Checklist after the update:**
    1. Check that the migrations are at 0195 and the `scheduler` runs.
    2. To use the map: under **Connections**, **Organisation**, **Company
       overview**, add Odoo. For invoices, the login needs `account.move` (see
       [Invoices in Odoo](user/company-overview.md#invoices-in-odoo)).
    3. Read the preview before you confirm: it names the departments that see
       the records now. Release areas to departments as needed.
    4. Look there again once it has been read: a problem is shown on the
       system.
  - **Going back to 0.86.1:** run `alembic downgrade 0189` first, with the new
    version still in place, then roll back app **and** capas tree. **The map is
    lost, what people corrected on it too.** Nothing changes in the connected
    systems. 0.86.1 cannot read what 0.87.0 stored about the Odoo capa in an
    organisation that installed it or clicked **Update** under 0.87.0: its
    agents go on using it, but it is missing where systems are connected until
    you upgrade again.
- **Upgrading to 0.86.1:** older faults. **Three migrations** (0187: one
  nullable column on `tool_invocation`, no rewrite; 0188: one new table,
  `lost_system_name`; 0189: one nullable column on `agent_run`, filled for
  every run, and two indexes; each gives up after waiting
  five seconds for a lock, run it again then), no new environment variables, Helm chart 0.35.1.
  - **During the update**, until 0188 and the first step of 0189 are through,
    starting a run and saving a department or an agent that names a system can
    fail. Try again afterwards; nothing is shown to the wrong person meanwhile.
  - **Lists of runs, reports, files and activity are fast again** in an
    organisation whose agents read a lot of data. 0189 fills its column a few
    runs at a time and holds nobody up, some seconds for 20,000 runs. Until it
    is through, also when it broke off, these lists are as slow as before.
    Start it again then, it goes on where it was. Nobody sees more or less than
    before at any time.
  - **`GET /flow-runs` answers in pages:** the newest 100 runs, up to 200 with
    `limit`, the next ones with `before=<id of the last run>`, one flow's with
    `flowId`. A script that read every run from one answer has to follow the
    pages.
  - **The same write on two systems now reaches both.** Within one task a call
    counts as already made per system, no longer for all of them. The rows
    departments have of one tool are one system, also after
    `oc8 consolidate-connections` folded them, so a repeat stays refused. Tasks
    that are open during the upgrade stay careful: what they did before it
    counts for every system, so a repeat is refused rather than sent twice.
    One message per person and task stays, whichever mailbox sends it.
  - **A webhook call that arrives while the last one still waits keeps its
    body.** It joins the waiting run while that run's task stays under 8,000
    characters, or gets a run of its own; a busy webhook may start more runs
    than before. Where **Messages from people arrive
    through this webhook** is on, every call gets a run of its own, so that no
    run answers one person with another's words in it.
  - **Two systems with the same name:** an agent's rule that names it asks for
    approval instead of allowing, until one of them has another name. "Never"
    stays "never".
  - Push and messenger notifications no longer get lost when a step inside the
    same transaction fails and is skipped.
  - Nor do entries of the audit log. What was lost before cannot be told
    afterwards: the chain stayed valid without it.
  - **A system that is disconnected while an agent works or waits** is no longer
    called from the next call on, reads and approved actions included, in every
    runtime. So is one whose settings are saved or whose test fails meanwhile,
    until it is connected again. A call that does not say which system it is
    for is refused as well then. This also holds for an
    agent the work is handed to, or comes back to, when it is given that very
    connection. A run that finds its systems by itself, any newly started one
    included, does use a capa's tool, a login chosen for the agent or a
    department's default connection that is not connected, as before: to stop
    that, switch the system off for the department or the agent.
  - **An approved action whose system was renamed or removed since** is not
    sent and not asked for again. The run and the approval say so, and that the
    task has to be started again. For a rename this holds for approvals asked
    for after the upgrade.
  - **A name that rules still use is not given to another system.** After a
    system is renamed or deleted, a department or an agent may still have rules
    under its name, an archived one included. Another system, added, renamed or
    installed as a capa, is refused that name until nothing uses it any more,
    or until whoever adds it confirms that the rules are meant for it, for
    example after a new address.
    The confirmation is in the audit log. The same system gets its name back
    without a question. Scripts that call the API confirm with `confirmedNames`.
  - **After the upgrade, check the rules if systems were renamed or deleted
    before.** oc8 only knows of names lost from now on; an older one is free,
    and a system that gets it still takes over the rules.
  - **After going back to an older version of an agent, check its systems** if
    a system was renamed or deleted and another one has its name since. Older
    versions alone do not keep a name; where nobody took it before you went
    back, it is kept from then on.
  - **Before you switch a system's entry on again** in a department or an
    agent, check that its name still means the same system: an entry that is
    switched off does not keep the name.
- **Upgrading to 0.86.0:** data rights. Nobody learns through an agent what
  they may not see in the connected system. The guide for the people who run
  the organisation is [Data rights](user/data-rights.md). **One migration**
  (0186), no new environment variables, Helm chart 0.35.0.
  - **Every agent that exists keeps working as before for 14 days.** Then it
    gives people only what their own login or a release allows. Oscar and
    every new agent follow that rule from the first day: **right after the
    upgrade, people without a login of their own get nothing from connected
    systems through Oscar's own look-ups** until somebody releases it. What he
    hands to an agent that is still in its 14 days is answered as before.
  - **Before you upgrade:** back up the database, and let running work finish
    if you can (see *Work that is open during the upgrade*). The migration
    first builds an index on `agent_run`, `CONCURRENTLY` in a step of its own:
    with a very large run history it takes a while, but runs can be written
    meanwhile, and what a failed build left behind is replaced. Then it adds two
    tables and some columns. That part gives up after waiting five seconds for
    a lock; run the migration again then. A development database that already
    ran an earlier state of 0186 has to go down to 0185 and up again.
  - **Update the app and the capas tree together.** The rules are read from the
    capas on disk, so they hold at once: nobody has to click **Update** under
    Capas. New versions: `odoo_mcp` 1.15.0, `email` 1.5.5, `google_workspace`
    1.7.3, `microsoft365` 1.12.3, `discord` and `slack` 1.0.3, `teams` and
    `whatsapp` 1.0.2, `mail_skills` 1.5.2, `personal_mail_assistant` 1.9.1.
    **Moving no longer deletes:** `mail_move` in `email` and
    `gmail_modify_labels` in `google_workspace` refuse the trash as a target,
    for every agent; moving to spam still works.
  - **Within the 14 days**, in every organisation, somebody who may configure
    departments for the whole organisation should:
    1. Open **Access & roles** and decide on each agent under **Agents that
       need a decision**. The notice about it comes from a daily job and can
       be a day late; a second one follows in the last three days.
    2. **Release agents that answer customers** to **People from outside**,
       for the systems they answer from. New agents of this kind need it from
       the first day. **Anybody who writes to the agent can then get all
       records of the released areas, other customers' too**; oc8 cannot limit
       this to the writer's own records. **Decide on these agents early:**
       what one person from outside wrote is kept from every other one only
       once the 14 days are over or decided (files at once). **Answering needs
       no release:** an agent that a mail or a message started may always read
       that message with its attachments and answer it in the same
       conversation, and move a mail or keep the answer to it as a draft. The
       messenger or mailbox itself needs a release only if the agent does more
       there: search the mailbox, read earlier messages, write to others, send
       files or WhatsApp templates, open files attached in a Teams channel, or
       answer from a flow, through another agent or after asking a colleague
       for a decision.
    3. **Check what these agents know.** Instructions, knowledge bases and what
       colleagues taught them can be told to anybody who writes, without a
       release.
    4. Release the mailbox or messenger to the **department** that looks after
       such an agent, or release the agent to it for **everything** there.
       Otherwise it no longer sees the conversations.
    5. Check every webhook that carries messages from people (a contact form,
       forwarded mail) and switch on **Messages from people arrive through this
       webhook**. It is off everywhere after the upgrade, and while it is off
       such a call counts as automatic work, which nothing limits.
    6. Tell people to connect their own logins, and release areas to
       departments that work without one. **Only a seat in the department
       counts:** the switch **All departments** on a person gives no released
       data. Add such people to the departments whose data they need.
  - **Automatic work is not limited yet.** Schedules, webhooks without the
    switch and changes in a system still use everything the agent reaches.
    Whoever may set schedules, webhooks or an agent's instructions can aim that
    work at data they may not see themselves, so check who holds these rights.
    A later version limits it to the areas of the agent's department.
  - **What stops after the 14 days**, unless released:
    - Agents started by a mail, a message or a GitHub issue, comment or review
      get nothing from connected systems but the mail or message itself, which
      they may answer. An agent started from GitHub cannot answer there
      either. These count as people from outside, also when a colleague wrote
      them. Schedules, changes in a system, pushes and pull request changes go
      on as before. Work started by an event that another run or a message
      caused counts like that cause.
    - **Personal agents** give other people nothing from connected systems,
      but may answer the message that came in. Nobody can release them. Their
      owners get a notice.
    - **The personal mail assistant** handles each new mail with that mail
      alone: it reads, answers, drafts and moves it, but cannot search the
      mailbox, list its folders or look into calendar and contacts. Its
      scheduled runs and its owner's chat read everything as before. The new
      texts say so; an assistant hired before keeps its old instructions, so
      its owner should add which mail goes into which folder.
    - Agents on the company's Odoo login can no longer open files or look up
      which login they use when somebody without an own login asks. Only a
      release for **everything** in Odoo covers that, and it covers all files.
      Products, calendar, activities and most tags are in no area either.
    - Runs started over the API with a plugin token get nothing, because oc8
      cannot tell who asked.
  - **What changes at once:**
    - **A person's own login comes first**, also during the 14 days, unless the
      agent is released to their department for everything in that system. Some
      people will see less than before. Handoffs never use a personal login. A
      delegated task or the work after a decision uses it for 24 hours, longer
      only where the agent is set to use each person's own login; flows and
      batches somebody started have no time limit.
    - **Chats with Oscar are private**, for administrators too. Whoever may stop
      runs can still stop his. His lines are gone from the activity feed, for
      the person as well, and so are runs of chats that were deleted.
    - **Chats with Oscar are no longer in the organisation export**, nor are
      his notes, proposals, open cards, "always allow" answers and
      responsibilities, nor other agents' runs that quote such a chat, or that
      quote any chat or file that was deleted later. **After a restore they
      are gone.** An answer another agent gave stays in, also if it quotes
      something pinned from an Oscar chat. After a restore, answers whose run
      is missing show only to the member of the chat. A dump of the database
      still holds everything.
    - **Somebody else's words end a person's part in a run.** After a free-text
      answer or any comment on a decision by another person, even "ok", the run
      goes on without the login and data rights of the person it was for. The
      approved call itself still runs as asked. A scheduled run answered in
      free text by anyone but its creator loses the creator's login.
    - **Administrators can stop a colleague's run, but no longer write into it
      or answer it.** A turn a colleague wrote in somebody's chat can only be
      stopped. Follow-ups that act for nobody belong to nobody.
    - **An approval counts only for the connection it was asked for.** A few
      cards may be asked a second time.
    - **Changing many Odoo records in one call is all or nothing**: one record
      in an area the person lacks refuses the whole call.
    - **Notes of unclear origin are not used for people from outside**: those
      from old event, webhook and handoff runs, and from runs that were
      deleted. For an agent in its 14 days this starts when they end. **Notes
      from a colleague's old chat count as inside**, also where the chat quoted
      somebody from outside: check them if an agent answers customers.
  - **What is hidden from now on** from people who may not see the data behind
    it: contents of runs, chats, files, tasks (titles too), board rows, cards,
    questions, handoffs, flow stages, batch rows, activity lines and notices.
    While an agent's 14 days run, only what was read with a personal login is
    hidden.
    - Whoever may decide a card or a handoff sees it **while it is open**, not
      afterwards, and cannot ask Oscar about it without the area. A handoff
      that holds somebody's personal data is not even shown while it is open.
    - After the 14 days, what a schedule read is hidden from its creator too,
      unless it is released to their department, the agent is released to their
      department for **everything** in that system, or it was read with their
      own login. Releasing the agent for some areas is not enough.
    - A customer conversation is hidden from handlers without that mailbox or
      messenger, also when the agent read nothing in it, and from those without
      an area the agent did read.
    - Messages of an agent to a person, and reminders, arrive without their
      text if that person may not see the data. Push messages for such cards
      say only that something waits. Members who may only look get the notice
      about a card without its text.
    - One hidden attempt hides the whole flow stage or batch row, and the error
      of a failed flow. After a stop, rows that never ran stay hidden too.
    - If a newer figure on a board is hidden, the older one shows without a
      hint.
    - **The audit log** keeps agent, person, time and outcome, but hides
      arguments, results and reasons, in the export as well. For runs that were
      deleted it hides them from everybody, and cards of deleted runs show no
      text. Rule tests, rule lookups and rule suggestions no longer store the
      compared value.
    - Rule suggestions made of values are hidden from people who may not see
      all of them. Those open at the upgrade disappear until the next decision
      on that action.
    - Older runs that name their person only by sign-in name are hidden from
      that person too.
    - Entries written before the upgrade (audit, activity, notifications) are
      not rewritten.
  - **Setting up rules and connections:** testing a rule on a real record needs
    the right to that record. Without it, Odoo field names are typed by hand.
    The test call of an HTTP connection shows only whether it worked, unless
    **Everything** in that system is released to the person. Releases
    belong to a system by name: they end when its last connection is deleted or
    renamed, or when a server added by hand gets another address or settings. A
    connection cannot take a name that has releases of another system.
  - **Work that is open during the upgrade:**
    - Runs started by an event, webhook, flow, decision or handoff that are
      still open count as "nobody knows who asked": with Oscar, and after the
      14 days with every agent, they get nothing. Decisions and handoffs that
      are queued use the organisation's login or are refused.
    - Chat turns that are running, queued or waiting go on without the person's
      login, data rights and usage attribution. The person can see and stop
      them and answer an open question, but not write into them. New messages in
      that chat are refused until the turn ends.
    - **Rules waiting for their test** have to be tested again.
    - Somebody who repeats a write from before the upgrade may see only that it
      was already done, not the result.
    - A message sent just before the upgrade may arrive twice within the hour.
    - During a rolling update, API processes of the old version do not hide live
      events yet. Keep the overlap short.
  - **Known limits:** Odoo's own error text can name a record of another area,
    and the selection list of a field can hold names if a custom module fills
    it. A refused extra step, such as asking which login is used, can leave
    "Connect your own login" on a run that otherwise worked. The page **What …
    can reach** takes a few seconds in a large organisation.
  - **For developers and API clients:**
    - New manifest keys for a tool pack connection that names areas:
      `data_areas`, `metadata_tools`, `unplaceable_tools`, `data_fields`,
      `path_arguments`, `value_arguments`, `field_list_arguments`,
      `relation_fields`, `to_many_fields`, `field_areas`, `filter_arguments`,
      `sort_arguments`, `refused_arguments` and `plain_arguments`; see the
      [manifest reference](developer/manifest-reference.md#data-areas-data_areas).
      A capa without them is one area, all or nothing.
    - **A trigger that delivers what a person wrote must say so** with
      `person_message = true` (see
      [capa triggers](developer/capa-triggers.md)). Without it, such an event
      counts as automatic work, which nothing limits.
    - A manifest posted over the API can no longer stand in for a capa that is
      on disk. A capa that was only ever posted, and is not on disk, has to be
      enabled again after the upgrade.
    - New endpoints under `/api/v1/data-rights`. Withheld content comes back
      empty with `contentHidden: true` (`contentWithheld` for an HTTP test
      call); clients should show that rather than an empty text.
    - `POST /runs/{id}/message` and `/runs/{id}/answer` answer 404 to anyone who
      may not steer the run. `mcpConnectionId` on `POST /agents/{id}/run`
      answers 422 `connection_not_available` for a connection the agent would
      not get by itself. Saving a connection can answer 409 if it changed
      meanwhile, or if its name is taken (`system_name_taken`).
  - **Rolling back to 0.85.0:** run `alembic downgrade 0185` first, then roll
    back app **and** capas tree. **From then on nothing is limited or hidden
    any more**, private chats with Oscar included. The downgrade deletes all
    releases, the 14-day dates and the webhook switches. After the next upgrade
    every agent that exists gets a new 14 days, and everything has to be
    released again.
    - 0.85.0 cannot read what 0.86.0 stored about a capa that uses the new
      keys. This concerns Odoo, `email`, `google_workspace`, `microsoft365`,
      `discord`, `slack`, `teams` and `whatsapp` in an organisation that
      installed them or clicked **Update** under 0.86.0. Their agents go on
      using them, but they are missing where systems are connected, and their
      setup cannot be saved until you upgrade again. If you may roll back, wait
      with **Update**. Other capas stay readable.
- **Upgrading to 0.85.0:** an Odoo login can reach Odoo directly, without the
  add-on "MCP Server". **No migration**, no new environment variables.
  - **Nothing changes until somebody switches a login.** Every login that
    exists stays on the add-on, also when it is renamed or gets a new password.
    A **new** login starts with "Directly" and a set of areas; both can be
    changed before it is saved. Over the API, a login created without `access`
    uses the add-on.
  - **Do this first:** update the app, then the capas tree (a plain `git pull`
    with Docker Compose does both), then click **Update** on Odoo under Capas
    (1.14.0), in every organisation. A connection that still starts
    `mcp-server-odoo`, because nobody clicked **Update** since 0.83.0 or
    because its launch was set by hand, does not know the switch. Logins that
    use the add-on keep working there. **A login set to "Directly" is refused**,
    in runs and in the connection test, with a message that asks for the
    update; it never goes through the add-on without its areas. The same holds
    for a launch set by hand that is spelled differently, such as `python` by
    its full path. The query under *Upgrading to 0.84.0* lists the connections
    that start `mcp-server-odoo` and says how to move them.
  - **How to switch:** open the Odoo login under Connections, set **Access to
    Odoo** to **Directly**, choose the **Areas** and check the connection. The
    password is not asked for again. It holds from the next call on. To switch
    back, choose **Through the add-on 'MCP Server'**; the chosen areas are kept
    for the next time.
  - **The areas** say what agents may do on the direct way: nothing, read,
    change or delete, for each area. "Other" takes the technical name of any
    further model. Without an area nothing is open. The rights of the Odoo user
    apply as well.
    - **Never open, not even under "Other":** Odoo's system settings, access
      rights, automations and the standard models made to hold keys,
      certificates or logins to other services.
    - **Passwords and keys in other models are never read.** Where the technical
      name or the label of a text or file field says that it may hold a
      password, key or token, agents cannot read it, filter, sort or group by
      it. They can still set it where the area allows changes. oc8 goes by the
      name and the label: a key in a field that does not say so can be read.
      That includes a custom field labelled in another language only, a
      property labelled "Password" on a task or lead, and a computed field
      that shows a key. Keep keys out of such fields, or limit them in Odoo.
    - People set the areas of **their own** login themselves. An administrator
      sets those of the organisation's logins. What the department and the
      agent may do still limits both.
    - **People can also switch their own login to "Directly".** The list of
      models set in the add-on then no longer applies to that login. Only the
      Odoo rights of that person and the guardrails in oc8 do, besides the
      areas the person chose. If the add-on's list is what keeps people from a
      model, limit it in their Odoo rights as well.
    - The areas do **not** limit the knowledge source (Odoo Documents and
      Knowledge): it reads what the Odoo user may read.
    - **A computed field can still show something from a closed area**, a
      credit warning on an order for example. Odoo does not say where such a
      field takes its value from, so oc8 cannot tell. Where that must not
      happen, limit the rights of the Odoo user itself.
  - **API keys:** on the direct way, a key made for another user than the one in
    the login is refused, by the connection check and by the agents' calls.
  - **Private addresses:** the direct way reaches an Odoo in your own network
    only if `OC8_OUTBOUND_ALLOWED_PRIVATE` (Helm: `oc8.outboundAllowedPrivate`)
    lists it, see *Reaching systems on your own network*. The add-on way needs
    no entry for the agents' calls, as before. Add the entry before you switch.
    Without it, the connection check refuses the address and names this
    variable. It says the same for an address that does not exist.
  - **Every tool server that oc8 starts itself now sees
    `OC8_OUTBOUND_ALLOWED_PRIVATE`**, third-party ones included. It holds no
    secrets, but it does hold the networks and host names you listed.
  - **Proxies:** the direct way does not use a proxy, not even one set in the
    environment of the Odoo connection. Where a proxy is the only way out to
    Odoo, stay on the add-on.
  - **Before Odoo 19** the direct way needs `/jsonrpc`. A firewall in front of
    Odoo must let it through. From 19 on it uses `/json/2`, and `/jsonrpc` for a
    password. A key on Odoo 19 is checked at `/jsonrpc` as well: Odoo must be
    reachable there, or the address must answer 404. A firewall that answers
    403 there blocks the login.
  - **Remove the add-on from Odoo only when no login uses it any more.** This
    lists the logins that still do, in every organisation; run it as the
    database's superuser:

    ```sql
    SELECT tenant_id, id, name, owner_member_id FROM credential
    WHERE credential_type = 'odoo_login'
      AND coalesce(field_values->>'access', '') <> 'direct';
    ```

    A connection with login values of its own, from before logins were shared,
    also uses the add-on and is not in the list. Set Odoo up again under Capas
    with a login to change that.
  - Over the API, a choice field of any login now takes only one of its listed
    options, spelled exactly like that; anything else answers 422
    `credential_select_option`.
  - `email` 1.5.4 changes comments only. You need not update it.
  - The backend image still contains `mcp-server-odoo` 0.9.0 (`/opt/uv-tools`),
    for connections nobody has updated yet. A later release will leave it out.
  - **Rolling back to 0.84.0** needs no database step. Roll back the app **and**
    the capas tree: 0.84.0 cannot read the Odoo capa of 0.85.0.
    - A login that works directly goes through the add-on again, and the areas
      have no effect. If the add-on is gone from Odoo, these logins stop
      working, so install it again first. Check its settings, too: they alone
      say then which models are open. The switch and the areas stay stored and
      hold again after the next upgrade.
    - 0.84.0 cannot read what 0.85.0 stored about the Odoo capa 1.14.0. In an
      organisation that clicked **Update** on Odoo, agents go on using Odoo,
      but Odoo is missing where systems are connected, and its setup cannot be
      saved until you upgrade again. All other capas stay readable, also those
      installed or updated under 0.85.0. A capa of your own is affected only if
      it uses one of the new attributes (`option_labels`, `levels`, `entries`,
      `preselect`, `names_account`, `credential_launch_values`).

  The Helm chart goes to 0.34.0 (values unchanged), `appVersion` 0.85.0.
- **Upgrading to 0.84.0:** oc8's own Odoo bridge. **No migration.** The
  `odoo_mcp` capa (1.13.0) starts the bridge it ships itself,
  `python -m mcp_bridge`, instead of the package `mcp-server-odoo`. In Odoo
  nothing changes: the add-on "MCP Server" is still required, with the same
  settings and logins.
  - **Do this:** update the app first, then the capas tree (a plain `git pull`
    with Docker Compose does both), then click **Update** on Odoo under Capas,
    in every organisation. Only that click changes a connection: it moves
    every Odoo connection still on a launch oc8 shipped to the new bridge,
    together with the `PYTHONPATH` the bridge needs, and brings the new rules
    below. A connection you renamed is moved too, and keeps its name. Your
    address, database, login and other environment values stay. If you had set
    a `PYTHONPATH` of your own, it is kept behind oc8's.
    If you clicked **Update** while the old app was still running, the bridge
    cannot start (`No module named mcp_bridge`): once the new app runs, turn
    Odoo off and on again under Capas.
  - **Until you click, Odoo keeps working on the old bridge**, but without
    the new rules below. An Odoo connection that is set up before the click
    starts the old bridge too, and is moved with the others. The image still
    contains `mcp-server-odoo` 0.9.0 for this, and starts it without PyPI.
    A later release will leave it out. Update Odoo in every organisation
    before that: a connection that still starts `mcp-server-odoo` then has to
    download it from PyPI, and does not work where PyPI cannot be reached.
  - **Connections oc8 does not move.** A launch you set by hand stays as it
    is, and so does a connection that was not created by the Odoo capa. If
    they start `mcp-server-odoo`, change them before a later release leaves it
    out. This lists every connection that still does; run it after the update,
    as the database's superuser. It shows only the names of the environment
    variables: their values can be secrets.

    ```sql
    SELECT tenant_id, id, name, department_id, config->>'_plugin_name' AS capa,
           ARRAY(SELECT jsonb_object_keys(config->'env')) AS env_names
    FROM mcp_connection
    WHERE config::text LIKE '%mcp-server-odoo%' AND NOT config ? '_retired_into';
    ```

    - `capa` is `odoo_mcp` and `env_names` has no `PYTHONPATH`: send only
      `{"command": "python", "args": ["-m", "mcp_bridge"]}` to
      `PATCH /api/v1/mcp/connections/{id}`. Without `env` in the request, the
      values stay as they are. Then disable and enable Odoo under Capas, which
      adds the `PYTHONPATH`, and test the connection.
    - `capa` is `odoo_mcp` and `env_names` has a `PYTHONPATH`: the bridge needs
      `/app/capas/odoo_mcp` first in it. For the shared connection (no
      `department_id`), open the setup of Odoo under Capas, choose the login
      and save: that writes the launch and keeps your entries behind it. For
      any other, send `env` in the same `PATCH`. It replaces the whole map, so
      it must hold every name in `env_names`. oc8 does not show the values:
      address, database and user are those of the Odoo login, and the rest is
      what you once entered. Take secrets from your password store, not from
      the database. Then test the connection.
    - `capa` is empty: set Odoo up under Capas and delete the old connection.
      Do not only change its launch: it never gets the rules for bulk writes
      and linked records described below.
    - To keep `mcp-server-odoo` without PyPI once it has left the image, install
      it in an image built on oc8's: `uv tool install mcp-server-odoo==0.9.0`,
      with `UV_TOOL_DIR` set to a folder the app's user can read. `uv tool run`
      then finds it there. `uvx mcp-server-odoo` does not work in the image,
      now or before.
  - **Bulk writes follow the rules for single writes.** A rule, limit or
    approval on `create_record` or `update_record` now also holds for
    `create_records` and `update_records`, for each record and for the total
    value. Usage limits count records, not calls.
  - **Removing linked records needs the delete approval.** An update that
    deletes, removes or replaces linked records (order lines, for example), or
    empties such a list, needs the approval `delete_record` needs, and is
    refused where deleting is forbidden. Replacing tags and similar plain
    links stays an ordinary update.
    Known limit: a change to linked records inside an update meets the rules
    of the outer model, not a condition on the inner one. A rule "never change
    `sale.order.line`" does not stop an update of `sale.order` that changes
    its lines.
  - **Records of a bulk write count towards the limit of changed records per
    run** (5 by default), of a bulk update as well as of a bulk create. Under
    0.83.0 neither counted. An agent that updates or creates six or more
    records with one call is now refused, and nothing is changed, unless its
    department allows more. Creating records one by one does not count, as
    before.
    - **Where to set it:** on the page of the department, tab **Connections**
      (**Guardrails** for a personal department), "Records one run may
      change". Empty means the default of 5, and "No limit" lifts it.
      One bulk call still takes at most 100 records, even without a limit.
      Changing it needs the right to manage departments.
      Agents on oc8's own engine take a new limit with their next run. Runs in
      an isolated runtime and through the MCP gateway take it at once, so
      lowering it can stop a run in progress.
      In a personal department, the owner is asked to confirm a higher limit;
      until they do, its agents cannot use the logins and triggers the owner
      had confirmed.
      Over the API: `PUT /api/v1/departments/{id}/limits` with
      `{"recordsPerRun": 20}` (`0` is no limit, `null` the default). A
      department template sets it for new departments with
      `limits.records_per_run` in its frame.
    - **Do this:** before you click **Update**, raise the limit in every
      department whose agents change more than five records in a run.
  - **Every record of a bulk update must have been read first**, one by one
    with `get_record` and in the same run. A search does not count. Under
    0.83.0 this was asked for single updates only. Large bulk updates
    therefore take more steps than before. Agents whose tools run through
    oc8's MCP gateway are not asked for it, as before.
  - **Counts, totals and sums on documents** may include a document that hangs
    on another document whose model is not enabled in the add-on. The document
    itself is never shown, but a person who may use the agent can confirm a
    guessed word in it through such a count.
  - **Activities:** an agent that creates an activity with `res_model_id`
    needs the model `ir.model` enabled for reading in the add-on.
  - The new bridge runs up to four calls at once. An Odoo connection with
    another launch keeps one call per session, as before. The same now holds
    for every capa: a connection whose launch you set by hand gets one call
    per session, also where the capa declares four.
  - New optional variable `OC8_MCP_LOG_LEVEL` (`DEBUG`, `INFO`, `WARNING`,
    `ERROR`; default `WARNING`): how much the Odoo bridge logs. oc8 copies a
    bridge's log to its own only when the bridge fails to start. In Helm, set
    it through `oc8.extraEnv`.
  - `/opt/uv-tools` and the build arguments `ODOO_MCP_VERSION` and
    `ODOO_MCP_DEPS_AS_OF` leave the backend image with a later release. Until
    then `/opt/uv-tools` must stay readable for the app's user, as under
    0.83.0. `uv` stays, for the Gitea and Jira capas.
  - **Rolling back to 0.83.0** needs no database step, but every Odoo
    connection that was moved stops working there (`No module named
    mcp_bridge`), because 0.83.0 does not have the new bridge. For each one,
    in every organisation:
    1. `GET /api/v1/mcp/connections` lists the connections. Take those with
       `pluginName` `odoo_mcp` whose `args` are `["-m", "mcp_bridge"]`.
    2. Send `{"command": "uv", "args": ["tool", "run",
       "mcp-server-odoo==0.9.0"]}` to `PATCH /api/v1/mcp/connections/{id}`.
       Leave `env` out: the values stay, and the `PYTHONPATH` in them does not
       disturb the old bridge.
    3. Test the connection.

    While on 0.83.0, do **not** click **Update** on Odoo, do not disable and
    enable it, and do not save its setup: oc8 still has the 1.13.0 capa stored
    and would write the new launch again, or refuse. If it happened, repeat
    step 2.
    In an organisation that first installed Odoo at 1.13.0, that **Update**
    goes through and stores 1.12.2; after upgrading again, its **Update** back
    to 1.13.0 is refused as already installed, so it stays on 1.12.2, without
    the rules for bulk writes, until the next version of the capa.

    **The rules for bulk writes are gone on 0.83.0.** `create_records` and
    `update_records` are then judged only by rules that name them, and an
    update that removes linked records counts as a plain update. A tool list
    saved under 0.84.0 that names the bulk tools still allows them. Where
    single writes need an approval or are limited, forbid the two bulk tools
    before you roll back.

    After upgrading again, disable and enable Odoo under Capas: that moves the
    connections back. Run the query above; for a connection it still lists,
    send `{"command": "python", "args": ["-m", "mcp_bridge"]}` in the same way
    as in step 2. Test the connections.
  The Helm chart goes to 0.33.0 (values unchanged), `appVersion` 0.84.0.
- **Upgrading to 0.83.0:** a pinned, preinstalled Odoo bridge.
  **No migration**, no new environment variables. What changes:
  - The backend image now preinstalls `mcp-server-odoo` 0.9.0 under
    `/opt/uv-tools` (`UV_TOOL_DIR`, which is now forwarded to MCP
    subprocesses). The `odoo_mcp` capa (1.12.2) launches
    `uv tool run mcp-server-odoo==0.9.0`. In the image, that starts the
    preinstalled bridge without asking PyPI. Before, each spawn resolved the
    unpinned package (0.4 s with a warm cache, 2 to 4 s after a container
    recreate). Outside the image, the first spawn fetches 0.9.0 once.
    Its dependencies are frozen at build time to what PyPI had on
    2026-12-21 (`ODOO_MCP_DEPS_AS_OF` in Dockerfile.backend), and the `uv`
    image is pinned to 0.5.31.
  - `/opt/uv-tools` belongs to root. If the backend and worker run as
    another user (a `securityContext.runAsUser`, a rootless runtime with a
    remapped uid), that user needs read and execute access to
    `/opt/uv-tools`. Without it the Odoo bridge cannot start.
  - **Refresh the capas tree** and click **Update** on Odoo under Capas.
    The update moves every Odoo connection that is still on the launch an
    earlier version shipped to the pinned one. A launch you set by hand is
    kept. Without the update, existing connections keep the unpinned launch.
  The Helm chart goes to 0.32.0 (values unchanged), `appVersion` 0.83.0.
- **Upgrading to 0.82.0:** faster MCP tool calls. **No migration**. Six
  optional settings, see *MCP sessions*: `OC8_MCP_SESSIONS_PER_LOGIN` (5),
  `OC8_MCP_SESSION_IDLE_S` (300), `OC8_MCP_SESSIONS_MAX` (64),
  `OC8_MCP_SESSIONS_PER_TENANT` (off), `OC8_MCP_LIMIT_INITIAL` (2) and
  `OC8_MCP_LIMIT_MAX` (16); Helm `oc8.mcp.*`. What changes for operators:
  - Every login kind's MCP session is now kept open and reused per person,
    department and access right, not only the older connection logins.
    Each stdio bridge session is a process: check `OC8_MCP_SESSIONS_MAX`
    against the container's memory.
  - `/finish` no longer closes a run's sessions; the idle timeout does.
    Sessions of evaluation runs therefore stay open for up to
    `OC8_MCP_SESSION_IDLE_S` and count toward the cap. Deleting a login
    closes every session started with it and its owner's sessions.
    Editing a connection (its command, environment, secrets, endpoints or
    the login a setup chooses for it) or deleting it closes all of its
    sessions, of every person, once the change is committed.
  - Calls run side by side under an adaptive limit (start 2, at most 16,
    halved on throttling); `Retry-After` is honoured up to 60 s. Throttled
    reads are retried up to 2 times; writes and timed-out calls never are.
    A limit lowered by a timeout is forgotten once that connection's last
    session for the identity closes. A capa may declare `concurrent_calls`
    (default 1, at most 16); eight bundled capas set 4, `email` stays at 1.
  - A turn's leading reads are now prefetched side by side for every model,
    whatever the model config's `parallel_tool_calls` says (that flag still
    controls whether the model is asked to batch), and also on consolidated
    tenants, whose runs reach each system through `tool_routes`. A call is
    prefetched only on the connection and under the tool name its own
    dispatch would use; the batch stops at the first call that resolves
    elsewhere or not at all. Expect more sessions per login, bounded by the
    adaptive limit. A read already queued on the pool can still reach the
    far system if a revocation lands mid-batch; its result is decided again
    at its turn and denied, and any file it fetched is deleted. Reads
    behind a write are never prefetched.
  - Warm-up runs only on the first step of a resumed run, not on a fresh
    run's first step, which lists the tools and opens the sessions on the
    way (a deviation from the design, which warmed every run's start).
  - The Live log's `durationMs` and the `avgToolCallDurationMs` KPI now
    cover the whole call on the isolated path (access, guardrails, session
    and bookkeeping included), so they read higher than before for the same
    call. Runs on the in-process engine keep the old meaning (the MCP
    request alone), so the KPI mixes both while both runtimes are in use.
    Each call's details show its six phases.
  - New metrics: `oc8.tool.call.duration{phase,path}`,
    `oc8.mcp.session.open{transport}`, `oc8.mcp.session.reuse{transport}`,
    `oc8.mcp.limit`, `oc8.mcp.throttled` and `oc8.mcp.retries`.
  The Helm chart goes to 0.31.0 (new `oc8.mcp.*` values), `appVersion`
  0.82.0.
- **Upgrading to 0.79.1:** fixes only. **No migration**, no new environment
  variables. A flow trigger can now be edited in full (listening agent, login,
  event settings, the filters and condition of a finished-event trigger) through
  `PATCH /api/v1/flow-triggers/{id}`, which re-runs every check it runs on
  create; its login ids are returned only to callers who may change
  that flow's triggers.
  Oscar's page keeps the open chat in the address, and a kept flow draft
  remembers the Oscar draft it came from. The Helm `appVersion` changes to
  0.79.1 (chart otherwise unchanged).
- **Upgrading to 0.79.0:** flows now follow departments. **Migration 0183**
  adds `org_member_department.flow_manage` (boolean, default off: the new
  **Manage flows** seat switch) and `flow_version.department_id` (the flow's
  owning department, an FK with `ON DELETE SET NULL`), which it backfills
  from each spec's **From department** (`spec.trigger.from_department_id`,
  set in the editor's flow panel) when that is a live, non-personal
  department of the same tenant; any other flow stays tenant-wide only. It is
  re-runnable and sets a lock timeout. **Behaviour changes:** existing seats
  now see their department's flows and runs (before, flows were tenant-wide);
  custom roles holding `flow:view` no longer see flows tenant-wide (the
  permission is no longer offered to custom roles); managing flows needs the
  seat switch or a tenant-wide `flow:manage`, so grant the switch where
  members publish today; non-member (plugin) tokens get 403 on the flow
  routes, except `POST /flow-versions/{id}/start`, which still admits a
  non-member token holding `run:start` and tenant-wide `flow:view`;
  `run:start` callers get 404 when they start a version owned by a
  department they cannot see; the Copilot's flow draft
  (`GET /copilot/flow-drafts/{id}`) needs management rights in the draft's
  department and, for an edit, in the department owning the flow now; the
  flows of an archived department become tenant-wide only (no seat counts
  in an archived department); a trigger whose creator no longer manages
  its flow is paused (`creator_flow_rights_lost`) on its next fire or as
  soon as the right is removed. Stages of agents a viewer cannot see show
  "Result not visible".
  Helm chart 0.29.0, `appVersion` 0.79.0.
- **Upgrading to 0.78.0:** the Copilot is now called **Oscar** and is
  always shown as the octopus. The web page moved from `/copilot` to
  `/oscar`; old links and installed apps redirect. **Migration 0182**
  renames the tenant's Assistant agent and its department from "oc8
  Assistant" to "Oscar" (only if an admin has not renamed them), resets every
  member's custom Copilot name to "Oscar" and changes the default name. The
  persona name and avatar can no longer be edited: `PATCH
  /api/v1/copilot/profile` answers 422 for `display_name` and `avatar`, and
  `GET` always returns "Oscar". **Unchanged:** the API paths
  `/api/v1/copilot/*`, the permission keys `copilot:use`, `copilot:manage`
  and `copilot:view` (existing role grants keep working), the realtime event
  names and the `oc8-copilot` skill name. A delegation by Oscar now shows in
  the live timeline with the octopus (new `delegatorIsAssistant` field on the
  live-run trigger). **Capas:** `telegram_approvals` 1.4.1,
  `whatsapp_approvals` 1.3.1 and `teams_approvals` 1.0.4 carry the new name;
  update them under Capas.
- **Upgrading to 0.77.0:** a new capa, `whatsapp`, lets an agent answer
  customers on WhatsApp (see [WhatsApp](user/integrations/whatsapp.md));
  nothing changes until an organisation installs it. **Migration 0181** adds
  the `conversation_messages` table (the log of customer conversations, which
  hands a run its recent history). **New setting:**
  `OC8_CONVERSATION_LOG_RETENTION_DAYS` (default 30) says how long those
  messages are kept. Core has new **GET handshake routes** for webhook
  subscriptions that need one, `/api/v1/events/{capa}/webhook/{tenant_id}`
  and `/api/v1/channels/{channel}/webhook/{tenant_id}`; they answer only with
  a challenge the login's verify token vouches for. **Existing
  `whatsapp_approvals` installs (capa 1.3.0):** in the capa's setup enter the
  Meta **App secret** (it was never stored before, so signed deliveries were
  refused) and a **verify token**, and set the callback of the approvals Meta
  app to `https://<oc8 host>/api/v1/channels/whatsapp/webhook/<organisation id>`
  with that token. The approvals channel now ignores deliveries addressed to
  any other phone number. Customer conversations also appear in run records
  (`agent_run.context`, tool calls, approval cards), and those stay until the
  run is deleted: the 30-day conversation-log limit does not cover them.
  Evidence pruning (*Pruning run evidence*, which needs both
  `OC8_EVIDENCE_SWEEP_ENABLED=true` and `OC8_EVIDENCE_RETENTION_DAYS`) only
  trims the session archive, not those records.
- **Upgrading to 0.76.0:** a new capa, `wordpress`, is available under Capas:
  tools for a self-hosted WordPress site (see
  [WordPress](user/integrations/wordpress.md)); nothing changes until an
  organisation installs it. **No migration**, no new environment variable. A
  capa preset's `approval_actions` may now also name single tools its
  connection serves, so a preset can hold approval for some tools and not
  others; existing presets are unchanged.
- **Upgrading to 0.75.0:** flows start on their own (schedule, webhook, capa
  event, an agent run or another flow finishing). **Migration 0180** adds
  `trigger.flow_id`, makes `trigger.agent_id` and `trigger.task_text`
  nullable, replaces the target CHECK with `ck_trigger_target` (exactly one
  of agent and flow; a flow's core finished-event has no listening agent),
  and adds partial indexes on a flow's triggers and on the finished-events'
  sources. On `flow_run` it adds `trigger_key` (unique per tenant, the
  exactly-once key), `started_by_trigger_id` (indexed, for the cap of 5 open
  runs per trigger) and `finished_at` (indexed). It follows 0.73.0's
  migration 0177 and runs through the `migrate` service on the next `up`.
  Its **downgrade deletes every flow trigger** (and their poll cursors); the
  runs they started stay. New endpoints: `GET`/`POST
  /api/v1/flows/{id}/triggers` (read with `flow:view`; write with
  `trigger:manage` and `flow:manage`, both tenant-wide),
  `PATCH`/`DELETE /api/v1/flow-triggers/{id}`,
  `POST /api/v1/flow-triggers/{id}/webhook-token` (a new secret URL, shown
  once), `GET /api/v1/flows/{id}/trigger-listeners` and
  `GET /api/v1/flow-trigger-sources/agents`. `POST /api/v1/webhooks/{token}`
  of a flow takes an optional `Idempotency-Key` header (1 to 200 characters;
  one run per key and trigger, no deduplication without it) and answers
  `{"status": "skipped"}` without a reason when it starts nothing. Every
  webhook body, **agent webhooks included**, is now capped at **256 KiB**
  (`413` above it), read before a database session opens: check senders that
  post larger bodies to an agent's webhook. Worker housekeeping runs a new
  sweep, `sweep_finished_triggers`, which starts any finished-event trigger
  whose after-commit start was lost (for example in a crash), exactly once.
  A new notification kind, `trigger.paused`, goes to a trigger's creator
  and the `flow:manage` members when a trigger pauses because its creator
  lost reach. No new environment variables.
- **Upgrading to 0.74.0:** a run log for knowledge sources and bases.
  **Migration `0178`** adds the nullable `ingestion_job.trigger` (`scheduled`,
  `manual` or `access_sweep`), `started_at` and `finished_at`, and the CHECK
  `ck_ingestion_job_trigger`. Catalogue-only, no table rewrite; `VALIDATE`
  scans `ingestion_job` once. Existing jobs keep NULL there and show their
  trigger as unknown. **Migration `0179`** builds two indexes on
  `ingestion_job`, `ix_ingestion_job_source_created` (tenant, source, newest
  first) and `ix_ingestion_job_kb_created` (tenant, base, newest first),
  `CONCURRENTLY` outside the migration transaction and without a statement
  timeout, so writers are not blocked; an INVALID leftover of a failed build
  is dropped and rebuilt. No new environment variables. New read-only routes
  `GET /knowledge/sources/{id}/runs` and `GET /knowledge/bases/{id}/runs`
  (permission `knowledge:view`, paged by `limit` up to 200 and `offset`).
  Helm chart 0.25.0, `appVersion` 0.74.0.
  **Rolling back to 0.73.0:** run `alembic downgrade 0177` first; it drops
  the two indexes (concurrently) and the three columns, so the recorded
  triggers and run times are lost.
- **Upgrading to 0.73.0:** Oscar plans whole solutions. **Migration
  0177** widens the `copilot_proposal.kind` CHECK to allow `solution`
  (constraint only, no table rewrite, under a 5 s lock wait); it follows
  0.72.0's migration 0176 and runs through the `migrate` service on the next
  `up`. Its **downgrade deletes every solution proposal** and its steps; what an
  applied solution created (departments, agents, changes) stays. New endpoints:
  `GET /api/v1/copilot/solutions/{id}` (the card, owner only),
  `POST /api/v1/copilot/solutions/{id}/apply` (the owner's apply; departments
  and agents land as the person's own publish, a flow only as a draft) and
  `GET /api/v1/copilot/flow-drafts/{id}` (the applied flow draft for the
  editor, needs `flow:manage`; gone seven days after the apply, `410`). A new
  realtime event, `copilot.solution`, goes to the proposal's owner only and
  carries ids only. In Agent mode Oscar has three new tools:
  `solution_options` and `check_flow` (reads) and `propose_solution` (stores a
  card; it never publishes, starts or archives a flow). No new environment
  variables.
- **Upgrading to 0.72.0:** learning from approvals by recipient domain.
  **Migration `0176`** adds the nullable `agent_rule_signal.recipient_domains`
  (JSONB, domains only) and widens `ck_agent_rule_suggestion_pattern` with
  `domains`. Catalogue-only, no table rewrite; `VALIDATE` scans
  `agent_rule_suggestion` once. No new environment variables. The new rule
  condition is the "Empfänger (alle)" field (every recipient) on actions
  whose capa declares `recipient_fields` (email 1.5.2, microsoft365 1.12.1,
  google_workspace 1.7.1). Helm chart 0.24.0, `appVersion` 0.72.0.
  **Rolling back to 0.71.0:** run `alembic downgrade 0175` first. It deletes
  open and decided `domains` suggestions, which 0.71's API cannot read. A
  rule with the recipients condition fails lenient parsing on 0.71: the
  set is read as broken and every call needs approval (fails closed, no
  other rule is lost). To keep the other rules running, remove such rules
  before rolling back.
- **Upgrading to 0.71.0:** a reworked flow editor. **No migration**, no new
  environment variables. A flow stage may carry an optional `title` (1 to 80
  characters, trimmed), shown instead of its id in the editor and the run view;
  specs without one load and run exactly as before. `GET /flows/startable-agents`
  also returns each agent's `departmentId`.
- **Upgrading to 0.70.3:** guardrail follow-ups. **No migration**, no new
  environment variables. The per-agent setup-read budget (20 reads a minute)
  is now shared by every API process through Redis; if Redis is unreachable,
  each process falls back to a budget of its own, still limited. A retest of
  a record rule whose record type comes from each call ("Datensatz-Art") can
  name the record type to test on, and such a rule then applies only to the
  record types it was tested on: a call on any other type is held as doubt,
  with no read. A 429 on a setup read names the real wait (`Retry-After`,
  now exposed through CORS). The Helm chart is 0.23.1, `appVersion` 0.70.3.
- **Upgrading to 0.70.1:** fixes only. **No migration**, no new environment
  variables. Deciding a flow's approval card in My work no longer warns that an
  agent run could not be resumed (`resumed` is now `null` on a decision that
  parks no run), and a failed agent stage says why its run ended (the new
  `failure` and `lastAttemptFailure` fields on a run's stages). The Helm
  `appVersion` changes to 0.70.1 (chart otherwise unchanged). The flow editor
  no longer asks for a trigger event: flows start by hand or through the API.
- **Upgrading to 0.70.0:** a person controls an agent: pause it, stop a
  run for good and switch its schedule or webhook on and off from its page.
  **Migration 0175** adds `run_cancellation.force` (boolean, default false;
  catalogue-only, no table rewrite); it follows 0.69.0's migration 0174 and
  runs through the `migrate` service on the next `up`. A paused agent
  (`agent.pause_reason = 'manual'`) is not started by a schedule (it moves on
  without firing, `last_skip_reason = 'agent_paused'`, nothing caught up on
  resume), a webhook, an event, an Oscar follow-up, a batch or a flow stage;
  a person may still chat with it or run it by hand. A sub-task that finishes
  while the lead that delegated it is paused leaves a reference to itself on
  the lead's task (`task.payload.pending_wakeups`, the sub-run id only, at
  most 50 per task); the lead's resume reads the result off the sub-run and
  hands it over once. A forced stop has the
  owning executor abort the call in flight (it waits up to about 5 s for a
  statement in flight to finish) and closes a run nothing owns any more at
  once; each executor polls its running runs for a forced stop every 2 s.
  **No new environment variables.** The Helm chart becomes 0.23.0,
  `appVersion` 0.70.0; its values are unchanged.
  - **Rollback to 0.69.0 or earlier** needs no data repair: run
    `alembic downgrade 0174` first (drops the column and keeps 0.69.0's
    rule-suggestion tables). Earlier releases do not honour a person's pause:
    schedules, webhooks and events start a paused agent again.
- **Upgrading to 0.69.0:** oc8 suggests rules learned from approvals. When
  people keep approving the same held call of an agent, its editors see a
  suggestion ("Vorschlag aus deinen Freigaben") on the agent page, on the
  approval card and as a notification; it is never applied by itself. See
  [Governance and approvals](user/governance-and-approvals.md#suggestions-from-your-approvals-vorschläge-aus-freigaben)
  and [Guardrails & Permissions](developer/guardrails-and-permissions.md#learning-from-approvals).
  - **Migration 0174** adds the tenant-isolated tables `agent_rule_signal`
    and `agent_rule_suggestion` (RLS `tenant_isolation`). It is
    catalogue-only and touches no existing rows; it runs through the
    `migrate` service on the next `up`.
  - Signals older than 90 days are pruned in the daily learning
    housekeeping. The agent's "Aus Ergebnissen lernen" switch and the
    tenant's learning setting stop suggestions too.
  - New audit events: `agent.guardrails.suggestion_created`,
    `agent.guardrails.suggestion_accepted`,
    `agent.guardrails.suggestion_declined` and
    `agent.guardrails.suggestion_superseded` (never names or values).
  - **telegram_approvals capa 1.4.0** adds a short suggestion hint and link
    to approval messages for the agent's editors. Reinstall or upgrade the
    capa to get it.
  - **No new environment variables and no Helm values change.** The Helm
    chart is 0.22.0, `appVersion` 0.69.0.
  - **Rollback to 0.68.0 or earlier** loses no data and fails closed. Those
    releases don't know the rule origin `learned`, so they drop an accepted
    learned rule when they read the agent's rules and mark the whole set as
    broken: every call of that agent, reads included, then needs approval,
    and a `never` rule still refuses (it is kept). The agent keeps working,
    only nothing runs on its own until the set is repaired. To keep the
    other rules, turn the learned rules into ordinary ones before rolling
    back: edit and publish each one by hand in "Was darf er?" on 0.69.0
    (an edit makes it `user`), or rewrite the origin in the agents and their
    versions. Run as the database owner (the migrate role); `agent` and
    `agent_version` are RLS tables:

    ```sql
    UPDATE agent SET guardrails = jsonb_set(guardrails, '{rules}', (
      SELECT jsonb_agg(CASE WHEN r->>'origin' = 'learned'
        THEN jsonb_set(r, '{origin}', '"user"') ELSE r END ORDER BY i)
      FROM jsonb_array_elements(guardrails->'rules') WITH ORDINALITY AS t(r, i)))
    WHERE guardrails->'rules' @> '[{"origin": "learned"}]';
    UPDATE agent_version SET payload = jsonb_set(payload, '{guardrails,rules}', (
      SELECT jsonb_agg(CASE WHEN r->>'origin' = 'learned'
        THEN jsonb_set(r, '{origin}', '"user"') ELSE r END ORDER BY i)
      FROM jsonb_array_elements(payload->'guardrails'->'rules') WITH ORDINALITY AS t(r, i)))
    WHERE payload->'guardrails'->'rules' @> '[{"origin": "learned"}]';
    ```

    The origin is not part of a rule's hash, so statuses stay valid.
    Rewriting a version's payload changes the content its stored
    `payload_hash` was computed from, so test-suite gate matches on those
    versions break; that is the stricter outcome. The two new tables are
    left behind unused; downgrading 0174 drops them.
- **Upgrading to 0.68.0:** flows get a canvas editor. **Migration 0173** adds
  `flow.layout` (the stored box positions) and runs through the `migrate`
  service on the next `up`; it is additive. A new endpoint,
  `PUT /api/v1/flows/{id}/layout`, saves a layout without creating a flow
  version; the flow list now also returns `layout` and `versionCount`. **No new
  environment variables.** The frontend dependencies `@xyflow/react` and
  `@dagrejs/dagre` (both MIT) are bundled into the built frontend. The Helm
  Helm `appVersion` changes to 0.68.0 (chart 0.21.0 otherwise unchanged).
- **Upgrading to 0.67.0:** guardrails can judge a record and a person's
  own actions. A rule's condition can read a field of the record the call is
  about (for example an invoice's total) and a rule can be scoped to an
  "own action", one exact call the person defines. A record rule is tested
  once at setup on a real example; an own action is checked against the
  tool's schema, not tested on a real call. **No migration**; the Helm chart's values are
  unchanged (chart 0.21.0, `appVersion` 0.67.0). See
  [Governance and approvals](user/governance-and-approvals.md#what-may-this-agent-do-was-darf-er)
  and [Guardrails & Permissions](developer/guardrails-and-permissions.md).
  - **Odoo capa 1.12.0** adds the `record_lookup` seam. Reinstall or upgrade
    the capa to get record fields for Odoo; other capas refuse record
    conditions until they declare a seam.
  - **Extra read calls.** Lookups are read calls on the agent's own
    connection (at most 3 per call, 4 s each, 8 s per call). They count
    against usage limits on that read tool and are audited as
    `agent.guardrail.lookup`. Setup reads are audited as
    `agent.guardrail_setup_read` (never values) and limited to 20 per
    minute per agent, shared by every API process through Redis (per
    process only while Redis is unavailable).
  - **Residual risk (TOCTOU).** oc8 reads the record once, immediately before
    the call, and checks that the response is the requested record. It does
    not read again right before dispatching, so the far system can still
    change the field in between (the gate time plus at most 8 s). A rule that
    must hold against concurrent edits needs the target system's own
    permissions as the backstop.
  - **Known limits.** An own-action "Nie" is not a robust ban (a slightly
    different call is not that action; use "Nie" on the tool or connection).
    A check path whose record type comes from each call can't be tested yet
    and stays out of effect. A tightening record condition does not fire
    when the call's `call_guard` value differs, for example a differently
    spelled entity on a generic connection whose far system accepts both
    spellings (Odoo model names are exact).
  - **Rollback to 0.66.0 or earlier** (no earlier release knows
    `own_actions`) needs no data repair and loses no data, and it fails
    closed. Those releases read a set with the stored key `own_actions` as
    broken: its envelope fails, so the whole set is dropped, every call
    needs approval, and a `never` rule needs approval instead of refusing.
    A record rule counts as doubt. To let them keep the other rules, strip
    the key first (optional), from the agents, their versions and their
    test suite runs:

    ```sql
    UPDATE agent SET guardrails = guardrails - 'own_actions' WHERE guardrails ? 'own_actions';
    UPDATE agent_version SET payload = payload #- '{guardrails,own_actions}' WHERE payload->'guardrails' ? 'own_actions';
    UPDATE agent_test_suite_run SET payload = payload #- '{guardrails,own_actions}' WHERE payload->'guardrails' ? 'own_actions';
    ```

    After the strip, a rule on an own action stays behind and floors its
    whole generic tool: a "Nie" rule refuses every call of that tool, any
    other rule holds every call of it for approval. Stripping the payloads
    also changes the content their stored `payload_hash` was computed from,
    so test-suite gate matches break; that is the stricter outcome.
- **Upgrading to 0.66.0:** agents learn from the outcomes of their runs.
  **Migrations 0169–0172:** 0169 adds the tenant-isolated `run_outcome` table
  (one row per outcome signal on a run); 0170 adds the nullable
  `token_usage_record.purpose` (`'learning'` marks the model calls oc8 makes
  to learn from a run, booked on the run's budget); 0171 adds `origin`,
  `source_run_id`, `reason`, `last_used_at`, `use_count` and `archived_at` to
  `memory_record`; 0172 adds `agent.learn_from_outcomes` (default on) and a
  partial index for live learned lessons. All are catalogue-only (no table
  rewrite). The worker's housekeeping archives learned lessons no run recalled
  for 90 days, once a day per deployment (a Redis gate). The Helm chart
  becomes 0.20.0, `appVersion` 0.66.0.
- **Upgrading to 0.65.0:** flows can repeat part of themselves. **No
  migration.** Agent stages that run again in a repeat round get a new run key,
  `flow:{run}:{stage}:r{n}[:{attempt}]`, from round 2 on; round 1 keeps the old
  `flow:{run}:{stage}[:{attempt}]`, so runs already in flight are unaffected.
  Anything that matches flow run keys by pattern must accept the `:r{n}` part.
  The Helm `appVersion` changes to 0.65.0 (chart files otherwise unchanged).
- **Upgrading to 0.63.0:** flow for-each stages, retries and timeouts.
  **Migration 0167** adds `agent_batch.flow_run_id` and `flow_stage_id` and
  makes the batch's `source_key`, `source_filename` and `source_content_type`
  nullable (a flow batch has no uploaded file). The Helm chart's values are
  unchanged (chart 0.18.0, `appVersion` 0.63.0).
  - **Flow batches** (a for-each stage runs as a batch) show up in the agent's
    Batch tab, labelled `Flow '<name>', stage <id>`. They can only be
    cancelled: pause, resume, retry and the token-cap edit answer 409, and
    no `batch.finished` notification is sent.
  - **For-each token cap:** a for-each stage's batch may spend its stage's
    `max_tokens_per_item` (10,000 to 2,000,000, default 400,000) times its
    items, at most 100,000,000 tokens. It is checked between items, so one
    item may overshoot it, as with any batch. Budgets still apply.
  - **Worker housekeeping on its own timer:** the run worker's sweeps (flow
    stage timeouts, batch and flow catch-up, stranded runs) now run every 60
    seconds beside the run being executed instead of only between runs, so a
    time limit fires on time while every worker is busy. Several workers run
    them concurrently; each sweep re-checks under row locks.
  - **Cancellation kind `flow_timeout`:** a run cancelled by a stage's timeout
    is recorded with this kind (watch for it in run reports).
  - **New route:** `GET /flow-runs/{id}/stages/{stage}/table` serves the
    whole table of a for-each stage as CSV (default) or XLSX (`?format=xlsx`) under the `flow:view`
    permission; no new setting is needed.
- **Upgrading to 0.62.0:** guardrails become per-agent rules ("Was darf
  er?"). Each agent decides in one place what it may do on its own, with
  approval or never, with a basic setting (Vorsichtig / Ausgewogen /
  Selbstständig) and rules in plain words. They replace autonomy levels,
  presets, the agent's narrowing rights and the shared department ceiling
  in the UI. Migrations 0163–0166 change the schema and rewrite stored
  settings, and the backend and worker must both be rebuilt. The Helm
  chart's values are unchanged (chart 0.18.0, `appVersion` 0.62.0). See
  [Governance and approvals](user/governance-and-approvals.md#what-may-this-agent-do-was-darf-er)
  and, for developers,
  [Guardrails & Permissions](developer/guardrails-and-permissions.md).
  - **Back up the database before upgrading.** A downgrade puts the stored
    settings back (agent rows, version and test-suite payloads, their
    hashes), but a version published after the upgrade has no backup: it
    stays as it is and loses its old settings, so the old code would run it
    without its rules.
  - **Migration 0163** (`guardrail_rules`) adds `agent.guardrails`, the
    agent's rules, versioned and published with the agent, and the table
    `agent_guardrail_rule_status` (one check status per rule version).
  - **Migration 0164** (`guardrail_rules_backfill`) converts every agent's
    old settings into rules that are at least as strict: its department
    frame, narrowing, euro thresholds, conditions, `only` lists, usage
    limits, autonomy and its own approval threshold. It does the same for
    every published version payload, so runs pinned to a version keep their
    behaviour, and for every test-suite payload, and recomputes their
    hashes. Every migrated rule is accepted and marked checkable. The tenant
    Assistant is left alone. Nothing is removed yet.
  - **Migration 0165** (`guardrail_legacy_strip`) reduces each narrowing to
    connection assignment (which connections, which login), and removes
    `autonomy` and `b5_grants` from agent definitions. It copies every row
    it changes into `agent_guardrail_legacy` first, and adds the rules to
    every connection confirmation, so confirmations that held keep holding.
    **Never prune `agent_guardrail_legacy`**: confirmation fingerprints read
    it for as long as a confirmation from before this upgrade exists, and the
    downgrade needs it.
  - **Migration 0166** (`guardrail_write_send_modify`) gives any
    department frame or agent narrowing that still carries the legacy
    `write`/`send` keys (in practice: departments from the CRM and helpdesk
    templates) its change rights back. Those entries carried the old
    `write`/`send`, which
    oc8 has read as "modify off" since those fields were merged, so 0164
    copied a **Nie** for change actions into their agents' rules. 0166
    sets `modify` from `write`/`send` wherever `modify` is not set (an
    explicit `modify: false` stays), drops the two fields on department
    frames, `frame_capa_defaults` and narrowings, and removes exactly
    those migrated **Nie** rules from the agents' working copies, versions
    and test suites (hashes recomputed, tested agents stay tested). A rule
    a person edited stays. Those agents then follow their basic setting
    for changes; Ausgewogen still asks before outward, delete and
    irreversible actions. Every changed row is copied into
    `guardrail_modify_legacy` first; **never prune it** either.
    **Connection confirmations of those agents stop holding** where a
    **Nie** was removed: that is a loosening, so the person confirms the
    agent again. Every other confirmation keeps holding.
  - **Expect more approvals right after the upgrade.** Migrated amount
    limits now also ask when a call carries no amount: a value oc8 cannot
    read is doubt, and doubt means approval. The tool gateway now applies
    the basic setting too. Both are stricter, never looser. A 0 € threshold
    still holds every call on its connection, reads included, until someone
    relaxes that rule.
  - **Shared departments are no longer a ceiling.** Their old limits were
    copied into the rules of every agent in them, and new hires (including
    from templates) still start from them until an admin removes them with
    **Alte Grenzen entfernen** on the department's tools tab. A connection a
    shared department switched off stays off for every agent. Saving a new
    or changed limit on a shared department is refused
    (`guardrails_live_on_agents`).
    **Admin limits on personal agents still apply**: a member's personal
    department frame stays an outer limit and appears on the agent as
    locked rows, "Vom Admin festgelegt".
  - **Skills:** a skill's `value_threshold` stays enforced as an outer floor
    outside the rules, as before; `prose_guardrails` stay unenforced
    guidance.
  - **Release notes:**
    - Oscar direct-access holds raised by a department policy no longer
      offer a personal "always allow".
    - Agents that had the old `autonomous` level no longer run
      irreversible actions without asking: no basic setting lets them, only
      a single action row with an explicit warning.
    - "Immer erlauben" on an approval card adds a visible rule to the agent
      when the person may edit it; everybody else keeps a personal standing
      approval. Standing approvals from before stay.
    - Agents of CRM and helpdesk template departments instantiated before
      may change data again (migration 0166); a person re-confirms their
      connections.
    - Picking **Selbstständig** for an agent with an Email connection (hire
      wizard, onboarding, agent page, Oscar) proposes rules that keep every calendar
      and contact action but free/busy at **Nie**, as the old "Answer on
      its own" preset did. A capa declares such proposals in its manifest
      (`selbststaendig_suggestions` on a tool-pack connection; email 1.5.1).
    - Known limits: a never on one exact address catches its `+tag`
      subaddresses only (block the domain or allow-list recipients for the
      robust form); migrated text and address conditions ignore case,
      spacing and address form; record lookups, own actions and learned
      suggestions come in later stages.
- **Upgrading to 0.61.0:** people stay signed in on a device. **Migration
  0162** adds the `member_session` table (a rotating, hashed record per
  device) and `org_member.sessions_revoked_at` (the member's revocation
  epoch). The Helm chart's values are unchanged (chart 0.17.0, `appVersion`
  0.61.0).
  - **Behaviour:** after a sign-in the browser keeps an httpOnly cookie
    (`oc8_remember`, path `/api/v1/auth`), and a person stays signed in on
    that device for 30 days of inactivity. Signing out, a password change,
    removing a member and a second-factor reset revoke it, and "Sign out on
    all devices" in the profile ends every device: the cookie of each stops
    working at once, and a device that is open right now can no longer renew,
    so it is signed out within an hour at most (the lifetime of an access
    token already issued; the epoch is checked when a session is renewed or
    refreshed, not on every request).
  - **`OC8_REMEMBER_SESSION_DAYS`** (default `30`; `0` turns the feature off
    and people sign in as before; the profile then hides "Signed-in devices").
    Helm: pass it through `oc8.extraEnv`.
  - **Use HTTPS:** the cookie is `Secure` on https, so serve oc8 over TLS.
  - **Behind a TLS-terminating proxy,** set `OC8_TRUSTED_PROXIES` (preferred:
    it also makes the cookie `Secure`). `OC8_FRONTEND_BASE_URL` alone only
    avoids the 403: without either, the refresh's same-origin check refuses
    with 403 and people sign in as before.
  - The frontend must call the API same-origin (`VITE_API_URL=/api/v1`, the
    default in the shipped images). See [Profile](user/ui/profile.md).
- **Upgrading to 0.60.0:** voice input everywhere. Migration 0161; the
  Helm chart gains an optional Whisper deployment (chart 0.16.0,
  `appVersion` 0.60.0, off by default). Rebuild the backend and the worker.
  - **Self-hosted transcription (optional):** the `whisper` service runs
    behind the Compose profile `speech`. Set `COMPOSE_PROFILES=speech` **and**
    `OC8_SPEECH_LOCAL_URL=http://whisper:8000/v1` by hand in `.env` (Compose
    cannot tell the backend that a profile runs), and optionally
    `OC8_WHISPER_MODEL` (default `Systran/faster-whisper-small`). On Helm set
    `whisper.enabled=true`; the URL is set for you. The first start downloads
    the model, so it can take minutes before the service is healthy. It runs
    on a CPU by default; see *Local transcription (Whisper)* for the GPU
    image. Organisations then pick **Local transcription (Whisper)** under
    Settings → Speech. Without it, nothing changes.
  - **Migration 0161:** `file_attachment.index_status` also allows
    `transcribing` (an audio chat file's transcription is running) and `done`
    (its transcript is the file's text); no new column. A downgrade hands a
    transcribed file over as inline text. Audio files (mp3,
    m4a/mp4, wav, flac, ogg/opus, webm, aac, amr; at most 25 MB) are now
    accepted as chat attachments and transcribed in the background by the
    worker.
  - **Messenger voice:** a linked member's voice message on Telegram or
    WhatsApp is transcribed by the `worker` service and echoed back as
    "🎤 <text>" before the Assistant answers; WhatsApp also takes typed
    messages to the Assistant now. Strangers' voice messages are never
    downloaded. `OC8_VOICE_WORKER_CONCURRENCY` (default 1) sets how many voice
    messages, and as many chat audio files, one worker process transcribes at
    once (`.env` for Docker Compose, `oc8.extraEnv` for Helm).
  - **Metering by real duration:** every transcription -- dictation, audio
    files, voice messages -- counts against the member's daily dictation
    minutes by the duration the transcriber reports (the recording cap rises
    from 12 MB to 25 MB). A reservation taken before the call is settled
    afterwards, so the usage export now has **credit rows**: a negative
    `platformUnits`, booked back-dated at the reservation's timestamp (up to a
    few minutes in the past) so it lands on the day it was reserved. Daily
    totals stay non-negative; a script that sums usage rows must not assume
    every row is positive.
  - **Accepted residual:** a recording whose header claims less than it holds
    can overshoot a member's daily minutes once -- by at most one recording,
    since one transcription per member runs at a time -- and is audited as
    `<origin>.audio.allowance_overshoot`.
  - **New audit actions:** `attachment.audio.transcribed`,
    `channel.audio.transcribed`, and `attachment.`/`channel.` variants of
    `audio.allowance_overshoot`; `chat.audio.transcribed` stays.
  - **Capas:** `telegram_approvals` 1.3.0 and `whatsapp_approvals` 1.2.0
    (voice; WhatsApp chat); the new first-party `local_whisper_provider`.
  - **Refresh the capas tree:** capas are not baked into the image. Update
    the `capas/` folder the backend and worker read (`OC8_CAPAS_PATH`) to this
    release before restarting them -- with Docker Compose a `git pull` does it
    for the bundled `./capas` mount; with Helm refresh what
    `backend.capas.hostPath` or the capas PVC holds; a hand-mounted folder
    must be copied over. Without it `local_whisper_provider` is missing (no
    local transcription is offered) and Telegram and WhatsApp keep their old
    capas, which cannot fetch voice messages.
- **Upgrading to 0.59.1:** the phone composer rests on the keyboard. No
  migration, and the Helm chart's values are unchanged (chart 0.17.0,
  `appVersion` 0.59.1).
- **Upgrading to 0.59.0:** a calmer phone composer. No migration, and the
  Helm chart's values are unchanged (chart 0.17.0, `appVersion` 0.59.0). Web
  is on by default in Oscar's composer for people who never chose; the
  phone's bottom bar has three tabs (the menu is the header's button).
- **Upgrading to 0.58.0:** calmer phone chrome and push that arrives. No
  migration, and the Helm chart's values are unchanged (chart 0.17.0,
  `appVersion` 0.58.0). See [Install oc8 as an app](user/install-as-app.md).
  - **Web push needs VAPID keys:** set `OC8_VAPID_PUBLIC_KEY`,
    `OC8_VAPID_PRIVATE_KEY` and `OC8_VAPID_SUBJECT`. Without them no push is
    sent; the in-app notifications still work. The pair is P-256: the public
    key is the uncompressed point and the private key the raw 32 bytes, both
    base64url without padding. `npx web-push generate-vapid-keys` prints such a
    pair, or with Python and `cryptography`:

    ```sh
    python -c "import base64;from cryptography.hazmat.primitives.asymmetric import ec;from cryptography.hazmat.primitives import serialization as s;k=ec.generate_private_key(ec.SECP256R1());b=lambda x:base64.urlsafe_b64encode(x).rstrip(b'=').decode();print('OC8_VAPID_PUBLIC_KEY='+b(k.public_key().public_bytes(s.Encoding.X962,s.PublicFormat.UncompressedPoint)));print('OC8_VAPID_PRIVATE_KEY='+b(k.private_numbers().private_value.to_bytes(32,'big')))"
    ```

    Generate the pair once and keep it: a new pair voids every existing push
    subscription. With Docker Compose, put the three in `.env`. With Helm, add
    them to `oc8.extraEnv`; take the private key from a Secret with
    `valueFrom.secretKeyRef` rather than writing it into the values file.
  - **Approval push goes only to who may decide:** a push for a new approval
    reaches the members who may decide that item, no longer the whole tenant.
  - **New notification kinds `approval.created` and `clarification.created`:**
    a new approval and a question for you, each with its own Push and
    Messenger setting.
  - **Behaviour change:** the messenger announcement of a new approval honours
    the member's `approval.created` messenger setting.
- **Upgrading to 0.57.0:** flows run agent and approval stages and pass
  results on. Migration 0160 changes the schema, and the backend and worker
  must both be rebuilt. See [Flows](user/ui/flows.md).
  - **Migration 0160:** the run source `flow` is allowed on `agent_run`;
    `flow_run.started_by` records the member who started a run (agent stages
    act as that member; runs started before stay without one, and their agent
    stages fail readably); `approval_request.agent_id` becomes nullable,
    guarded by a CHECK that only `flow_approval` cards may omit it.
  - **New notification kind `flow.finished`:** one per run, sent to the
    starter when the run ends `completed`, `failed` or `rejected`. Agent
    stages never send `run.failed`.
  - **New endpoint `GET /flows/startable-agents`:** the agents the caller may
    use in an agent stage.
  - **Behaviour change:** a rejected handoff stage now ends the run or
    advances the stages listening to `<stage>.rejected`; before, the run
    stayed open. `POST /flows/{id}/start` with a handoff type that has since
    been deleted now answers 201 with a failed run, not 400.
- **Upgrading to 0.56.0:** decision-model follow-ups. No migration, no new
  settings, and the Helm chart's values are unchanged (chart 0.17.0,
  `appVersion` 0.56.0). See [Decision models](#decision-models).
  - **Decision thresholds** can now be set per purpose by an org admin under
    **Models → Decision thresholds** (`GET`/`PUT
    /api/v1/settings/decision-thresholds`, `model:manage`). Values stored
    earlier under `decision_thresholds` keep working.
  - **Auto's estimate takes no second connection while it runs**: it calls
    the decision model on the turn's own connection, and its 4 s / 1.5 s cap
    now bounds only the network call. The usage and audit event of every
    decision are written in a short session of their own that commits at
    once, so a turn that fails afterwards no longer loses them; for Auto
    that write runs in the background, and the turn does not wait for it. A call Auto
    cuts off is now audited as timed out (still not metered).
  - **The decision LLM step forces its tool call** (`tool_choice`) where the
    provider supports it. Answers without it are counted as
    `llm_no_tool_call` in the `decision` audit event and in a
    `decision_llm_no_tool_call` log line.
- **Upgrading to 0.55.0:** oc8 on the phone. No migration. Phones get a
  navigation drawer and a bottom tab bar, `/approvals` is a full-screen page,
  and an approval push notification opens that approval. iPhone web push needs
  the app added to the Home Screen (iOS 16.4 or later); see
  [Install oc8 as an app](user/install-as-app.md).
- **Upgrading to 0.54.0:** decision models and trigger conditions. See
  [Decision models](#decision-models).
  - **Migration 0159** adds `trigger.precondition` (the "Only start if …"
    text, empty for every existing trigger) and
    `event_source_cursor.skipped_event_keys` (events a condition skipped, so
    they are not asked about again).
  - **New settings**, all optional: `OC8_DECISION_LOCAL_ENDPOINTS` (default
    empty: no decision model is local), `OC8_DECISION_MAX_CONCURRENCY` (4),
    `OC8_DECISION_POLL_BUDGET_S` (30) and `OC8_DECISION_PUSH_BUDGET_S` (5);
    Helm `oc8.decision.*` (chart 0.17.0).
  - **Nothing changes without a decision model**: Auto keeps its keyword
    rules (the Auto model form shows *Compare decision-model routing before
    using it* only once there is one), and a trigger checks nothing until
    someone gives it a condition (then the agent's model answers it). With
    a decision model, Auto only records what the decision model would have
    picked until an admin turns *Compare decision-model routing before
    using it* off.
  - What is new to see: the provider list (**Add provider**, **New model**)
    now shows the two decision providers, **TypeSafe Jev** and
    **Self-hosted decision model (Laya)**, and the audit log a new
    category, `decision`.
- **Upgrading to 0.53.0:** the `email` capa reaches mailboxes over JMAP and
  gains a calendar and contacts. No migration; rebuild the images, since the
  backend has a new dependency.
  - **`email` 1.4.0** adds JMAP (RFC 8620/8621) as a third protocol next to
    IMAP and POP3, calendar tools (JMAP Calendars, or CalDAV) and read-only
    contacts tools (JMAP Contacts, or CardDAV). Existing logins are
    unchanged: a stored login stays IMAP or POP3, in UTC, without calendar
    or contacts. See [Email](user/integrations/email.md).
  - **New dependency `defusedxml`** (and `types-defusedxml` for development),
    for the CalDAV/CardDAV XML.
  - **Private addresses:** `OC8_OUTBOUND_ALLOWED_PRIVATE` (the poller and
    the connection test) and `OC8_MCP_EMAIL_ALLOWED_PRIVATE` (the tools) now
    also govern JMAP, CalDAV and CardDAV hosts, and every host their answers
    name. A JMAP or DAV server on the company network needs both.
  - **Login forms hide the fields that do not apply** to the chosen value of
    another field (`shown_when` on a login field), for example the SMTP
    fields of a JMAP mailbox. A capa without it shows every field, as before.
  - **`mail_skills` 1.5.0** arranges meetings and answers invitations with
    the calendar of any mailbox. **`personal_mail_assistant` 1.9.0** uses
    the mailbox's calendar and contacts and asks its owner before every
    calendar change. Assistants hired before keep what they were hired with.
- **Upgrading to 0.52.1:** batch-run fixes. Migration 0158 adds
  `agent_batch_row.runs_started` (filled from `attempts`), so a row the budget
  stopped gets its attempt back without its next run reusing the stopped
  run's key. A new batch's token cap now starts at 50,000 tokens per row
  (was 20,000); existing batches keep their cap. Archiving an agent ends its
  started batches. Run links in result downloads are built from
  `OC8_FRONTEND_BASE_URL`, no longer from the request's `Origin`: set it to
  the URL people open oc8 at.
- **Upgrading to 0.52.0:** batch runs. Migration 0157 adds the tables
  `agent_batch` and `agent_batch_row` and the run source `batch`. No new
  permission. Batch runs count in KPIs and budgets, stay off the activity feed
  and notify once per batch. The original files sit in the object store under
  `<tenant>/agent_batch/` and are not part of backups; the rows are. See
  [Agent batches](user/ui/agent-batches.md).
- **Upgrading to 0.51.0:** agents can notify their person, and the mail
  assistant watches deadlines. No migration.
  - **New core tool `notify_owner`** for every agent except Oscar: a
    notification under the bell, by push and on connected messengers, of the
    new kind "Messages from your agents" (each person can switch push and
    messenger off in their profile). A web link in it must be exactly a record
    link a tool result gave that run (the record link registry that answer
    links are checked against, e.g. a mail's webLink), on a host that a
    first-party or verified capa's connection the agent holds names exactly
    in its `record_url.native_url_hosts` (no wildcard entries); anything else
    must be an oc8 path. A messenger cleared below
    `internal` (a channel's default ceiling is `public`), and every channel of
    a run that read restricted material, gets only "<agent>: Eine Nachricht
    wartet in oc8." and the bell link. Push above `internal` now gets
    a neutral title and no body for every notification kind; a decided
    approval pushes "Genehmigt: eine Anfrage" / "Abgelehnt: eine Anfrage".
  - **Messenger replies:** Telegram and WhatsApp show no link previews,
    Telegram no longer links an `@handle` (email addresses stay as they are),
    and Teams replies are plain text: markdown in an Oscar answer is turned
    into readable text, a link shown as `label (url)`.
  - **Mail assistants hired before 0.51.0 keep what they were hired with**:
    their triggers, mission and assigned skills. Hiring does not re-sync from
    a newer template, and no tool does it later. The Outlook skill "Watch
    deadlines in Outlook mail" reaches them on its own (it is assigned
    automatically); for the rest the person, on the agent's page, adds a
    schedule trigger `0 8,14 * * 1-5` with the deadline check task (Triggers),
    assigns "Track deadlines" (Skills) and adds the deadline lines to the
    mission -- or hires the assistant again.
- **Upgrading to 0.50.0:** no migration. Tool packs can now receive pushed
  events through a webhook, `POST /api/v1/events/{capa}/webhook/{tenant_id}`,
  which must be reachable from the internet for a capa that uses it (the
  bundled Caddy already forwards `/api/*`; a proxy of your own in front of it
  must not block the path). Its per-client limits read the client address
  from `X-Forwarded-For` only from trusted proxies (see [Client addresses
  behind proxies](#client-addresses-behind-proxies)):
  - *Docker Compose:* a new `edge` network (`10.250.99.0/24`) joins Caddy,
    the backend and the frontend, with Caddy at the fixed address
    `10.250.99.10`, and `OC8_TRUSTED_PROXIES` defaults to exactly that
    address. Run `docker compose up -d` (not only a restart) so the network
    is created. If the subnet collides with one of your host's networks, or
    you run **more than one stack on the host** (a second install, an E2E
    stack from a worktree), give every extra stack its own /24 in its `.env`
    with `OC8_EDGE_SUBNET` and `OC8_EDGE_CADDY_IP` together, e.g.
    `10.250.100.0/24` and `10.250.100.10`; otherwise its `up` fails with
    "Pool overlaps with other one on this address space". A proxy of your own
    in front of Caddy needs `OC8_TRUSTED_PROXY_HOPS=2`.
  - *Helm:* chart 0.14.1 adds `oc8.trustedProxies` (default: the private
    ranges) and `oc8.trustedProxyHops` (1). Narrow `trustedProxies` to the CIDR
    of your Caddy or ingress pods when other workloads can reach the backend
    Service, and always with `backend.containerSocket.enabled`. A `LoadBalancer`
    Caddy Service now gets `externalTrafficPolicy: Local` by default, so it
    keeps client addresses; traffic is then only sent to nodes that run a
    Caddy pod. Set `caddy.service.externalTrafficPolicy: Cluster` to keep the
    old behaviour.

  A new capa, `teams`, runs an agent as a Microsoft Teams bot that starts on a
  mention or a direct message (see [Microsoft Teams](user/integrations/teams.md));
  nothing changes until an organisation installs it. It needs its own Azure
  Bot, not the one `teams_approvals` uses (now 1.0.2, which refuses a shared
  one). The `microsoft365` capa is 1.11.0: with the new **Teams as me**
  checkbox at connect, a person lets their agent read and write their Teams
  chats and channels as them. That option asks for five more delegated
  permissions, one of which (`ChannelMessage.Read.All`) needs admin consent;
  existing connections keep working and reconnect only to use it. See
  [Teams as the signed-in person](MICROSOFT365.md#teams-as-the-signed-in-person).
- **Upgrading to 0.48.0:** organisation-wide documents without a sign-in.
  Migration 0156 adds `data_source.org_wide_without_sign_in` (default off).
  **Effect of the upgrade:** a source that already follows source permissions
  stops showing its organisation-wide documents to members without their own
  Microsoft login and to runs without a person (scheduled, triggered, handoff
  and flow runs) — oc8 cannot tell those members from B2B guests. People with
  their own Microsoft login are unaffected. Where everyone in oc8 belongs to
  your organisation, or a scheduled agent must answer from those documents, an
  admin turns on **Show organisation-wide documents to everyone** on the data
  source (audited as `knowledge.source_org_wide_changed`). The `microsoft365`
  capa is 1.9.0. See
  [Source permissions](user/ui/knowledge-source-access.md#organisation-wide-documents-without-a-sign-in).
- **Upgrading to 0.47.0:** agent tests. Migration 0155 adds the tables
  `agent_test_case`, `agent_test_suite_run` and `agent_test_result`, the column
  `agent.test_gate` (default `warn`) and the run source `rehearsal`. A new
  permission, `agent_test_gate:manage` ("Set the test gate"), is granted to
  department managers, admins and the owner of a personal agent; it cannot be
  delegated. Nothing changes for agents without test cases. Where a gate is
  switched to `block`, publishing needs a passing test of the exact draft. Test
  runs cost tokens like any run. Claude Code, Codex and plugin runtimes do not
  support tests; for them the gate does nothing. See
  [Agent tests](user/agent-tests.md).
- **Upgrading to 0.46.0:** two migrations (`0153`, `0154`). A knowledge
  source can now follow the source's own permissions: a SharePoint or
  OneDrive document reaches only the people SharePoint lets read it. See
  [Source permissions](user/ui/knowledge-source-access.md) for what people
  see, and [Connecting Microsoft 365](MICROSOFT365.md#knowledge-that-follows-sharepoint-permissions)
  for the app registration. `0153` adds the `kb_document_access` table (one
  access list per document and base) and four `data_source` columns
  (`follow_source_access`, `access_schedule_cron`, `last_scheduled_sync_at`,
  `last_access_sweep_at`); `0154` lets an app login sign in with a
  certificate (`grant_type = 'client_certificate'`). The `microsoft365` capa
  is 1.8.0.
  One-time effects of the upgrade -- check them before you upgrade:
  - **Every Microsoft 365 document is ingested once more.** A SharePoint or
    OneDrive document's content hash is now Microsoft's own file hash
    (`quickXorHash`, else the `cTag`), not a digest of the extracted text,
    so the first sync of each Microsoft 365 source after the upgrade
    re-ingests every document once. Budget the embedding cost and time for
    it. Later syncs read only what changed (Graph drive delta, which is now
    recursive: subfolders were never read before).
  - **Source schedules now run.** `schedule_cron` on a data source was
    stored but never executed: sources synced only when someone pressed
    *Sync*. The housekeeping tick now queues a sync per knowledge base the
    source feeds when its schedule is due. After the upgrade every source
    with a schedule set starts syncing on it. There is no burst: a schedule
    that never fired is only stamped on its first tick and counts from then,
    and a worker back from downtime fires each schedule once, not once per
    missed slot. A source never synced into a base is not scheduled -- its
    first sync stays manual. Clear the schedule on a source you do not want
    synced automatically. Schedules are read in the organisation's timezone.
  - **Existing Microsoft 365 sources do not follow permissions yet.**
    *Follow source permissions* is opt-in per data source: the migration
    leaves every existing source off, so knowledge does not vanish on
    upgrade, and existing sources keep returning every document to every
    agent that may search the base, as before. New Microsoft 365 sources
    start with it on. Turning it on for a source that already holds
    documents starts a permission check and a content sync of every
    knowledge base the source feeds right away; until oc8 has read a
    document's permissions, that document is hidden from everyone. A
    document ingested before 0.46.0 has no recorded version, so the check
    cannot vouch for it: it appears once the sync has read it again. Each
    sync reads at most the source's `maxFiles` documents, so on a large
    source documents appear over several syncs (on its schedule, or start
    them by hand). Turning it off deletes the source's stored permission
    lists; turned on again, documents stay hidden until their permissions
    have been read again. Chunks ingested before oc8 recorded which source
    produced them (no `data_source_id`) are not covered by source
    permissions until they are ingested again.
  - **Office and JSON files from SharePoint and OneDrive are now ingested.**
    Word, Excel, PowerPoint and JSON files from these sources failed to
    ingest before (their text was extracted, but handed on under the
    original file type, which the ingest pipeline then refused). The first
    sync after the upgrade adds them, together with the re-ingest above.
  To follow SharePoint permissions, the app registration needs:
  - **A certificate instead of a client secret.** SharePoint's own REST
    API, which oc8 reads for classic site groups (Owners, Members,
    Visitors), accepts only certificate-issued app tokens. The setup form's
    *Sign-in method* is `certificate` by default and takes two steps:
    1. Submit the form. oc8 creates the key pair and shows the public
       certificate (copy or download `.cer`, both thumbprints, the expiry).
       The private key stays in oc8's secret store and is never shown.
    2. Upload the certificate to the app registration (*Certificates &
       secrets* → *Certificates* → *Upload certificate*), then click
       *Verify*: oc8 signs in once with it and saves the connection.
    Switching an existing client-secret connection to a certificate stops it
    working until the certificate is verified. With a client secret, every
    site-group read is refused and the documents shared only through a site
    group stay hidden (reason *classic site group*).
  - **Read-only application permissions, then admin consent again:**
    Microsoft Graph `Sites.Read.All` and `Files.Read.All` (content, the
    delta stream and each file's `/permissions`), `GroupMember.Read.All`
    (a person's groups through `transitiveMemberOf`, and Microsoft 365 group
    owners), `User.Read.All` (a person's `userType`, so a guest never counts
    as "everyone in the organisation", and the object id behind a SharePoint
    site user); and **SharePoint** (the *Office 365 SharePoint Online* API,
    not Graph) `Sites.Read.All` for the site-group reads. Click *Grant admin
    consent* after adding them. oc8 needs **no** `Sites.FullControl.All` and
    no write permission for this.
  - **People connect their own Microsoft account.** A person sees a document
    shared with them, or with one of their groups, only once they have
    connected their own Microsoft account in the source's tenant on the
    Connections page ([Letting people connect their Microsoft or Google
    account](#letting-people-connect-their-microsoft-or-google-account)).
    Without it they see the documents the whole organisation may read. Runs
    that answer no person (scheduled, triggered, manual, handoff and flow
    runs) see only those as well.
  How fast a change reaches oc8:
  - **Content** (new, edited, deleted or moved files): within the source's
    sync schedule. 15 minutes is recommended.
  - **Permissions** (a share added or removed, a site group changed): by
    the next permission check, every night at 03:00 organisation time, or on
    the source's own `access_schedule_cron`. Without the
    `Sites.FullControl.All` permission Graph's delta stream does not report
    sharing changes, so the nightly check is what picks them up. Group
    membership changes in Entra reach a person within 10 minutes.
  - **People with their own Microsoft login** get a live check on top:
    right before an answer, oc8 asks Microsoft with that person's own login
    whether they can still open each of the top 10 documents, within 2
    seconds. A revoke applies at once; a document the check cannot confirm
    (error, timeout, throttling) is left out of that answer.
  Also note:
  - **Agent tools are not filtered.** Following permissions applies to
    knowledge retrieval only. An agent whose Microsoft 365 tools run on a
    shared or service login reads what that login can read. Give agents
    per-person logins where tools must respect each person's access.
  - **An external vector index is not searched for a base that holds a
    source following permissions**, because it cannot filter by access.
  - The data source card shows how many documents carry permissions, how
    many the whole organisation may read, how many are hidden from everyone
    and why (classic site group, site user without a directory id,
    permissions unreadable, no permissions delivered), and the last
    permission check.
- **Upgrading to 0.45.0:** no migration. Agents can now look at images, and
  build decks on a company template. Isolated runs get a local tool,
  `view_images` (up to 4 `/workspace` images per call; PNG, JPEG or WebP,
  at most 2 MiB and 8000 pixels on a side each, checked in the shell and
  again on the server -- Anthropic refuses an image over 5 MB of base64 and
  a request over 32 MB); in-process runs get it too and pass run-file
  references. It is offered only when the model can see: set
  `supports_vision` on the model config, or, for an Auto config, on at
  least one of its tiers. The images reach the model as a user message
  after the tool results. The newest 4 viewed images stay in the run's
  context -- counting those queued for the next step -- and older ones are
  replaced by a note. Context trimming counts 1500 tokens per image. Stored
  run context can therefore hold up to 4 viewed images, about 11 MB of
  base64 at the worst case (4 x 2 MiB): size the database and the run-state
  storage with that in mind.
  Also check, before you enable this:
  - **Behaviour change: isolated Auto configs are now routed on every step.**
    Before 0.45.0 an isolated run did not route an Auto config: the step
    went to the router's local fallback (`ollama` with the model name
    `router`) and failed unless model fallbacks were set. It now picks a
    tier per step the same way the in-process engine does (per-turn rules
    for chat, and `needs_vision` when images are present). Tier choices and
    metering now show the routed model, so cost reports for isolated Auto
    agents will change. Note:
    - Routed tiers may be cloud models: isolated Auto agents that used to
      run on the local fallback can now cost money.
    - Restricted runs need a local tier. An Auto config counts as local
      only when every tier is local; otherwise restricted knowledge is left
      out of the run's context, and a step that carries restricted material
      is routed to a local tier. When no tier can take a step, the run
      fails with "Auto model router misconfigured: ...".
    - An Auto config with at least one vision tier now also gets the task's
      own images (chat attachments) on isolated runs.
  - **Isolated runs now take a model's locality from its *Locality* setting**,
    as in-process runs already did, not from the provider name. A local
    model (an Ollama config, for example) left at the default *cloud* label
    no longer gets restricted knowledge in its context on isolated runs:
    set its locality to *local* in the model catalog.
  - **Rebuild or re-pull the isolated runtime images.** The shell that
    reads the images and enforces their limits is baked into the image; an
    older image cannot serve `view_images`.
  - **Previews and render checks leave charts blank.** The hardened renderer
    (no network, short-lived sandbox) does not draw charts, so a chart shows
    as an empty area in approval previews and in the agent's own render
    check. The file itself is unaffected.
- **Upgrading to 0.44.0:** no migration. Agents can now work on an office
  file where it lives -- OneDrive, a SharePoint library or Google Drive --
  and put the result back, without the file's bytes ever reaching the model.
  The `microsoft365` and `google_workspace` capas (1.5.0) add
  `files_download` and `drive_download` (classed **read**: they fetch a file
  of up to 25 MiB into an isolated run's `/workspace/input/`; `drive_download`
  exports a Google Doc, Sheet or Slides file as `.docx`, `.xlsx` or `.pptx`),
  and a `file` argument on `files_upload`, `files_update_content`,
  `powerpoint_replace_file`, `drive_upload` and `drive_update_content`
  (classed **modify**, as before) that takes a file of the run such as
  `/workspace/output/report.pptx`. oc8 pins that file to its attachment id
  before the call is decided, so an approved upload sends exactly the bytes
  the approver saw. `drive_upload` and `drive_update_content` also take
  `convert_to_native` to keep a Google file native. The guardrail presets that
  list file tools now list the download tools too; a department frame or
  agent narrowing with its own `only` list needs them added by hand. Each capa
  also ships a skill -- *Work on a OneDrive or SharePoint file*, *Work on a
  Drive file* -- assigned automatically under the same rules as the document
  skills (isolated runtime, `OC8_AGENT_RUNTIME_FEATURES=office`, the capa's
  tools granted). Files go up to 25 MiB each; Microsoft 365 uploads above
  4 MiB and Google uploads above 5 MiB use a chunked (upload session /
  resumable) upload, so nothing else needs raising. The approval card of a
  held upload now shows each file's name, size and target, and a preview of
  its first three pages. oc8 renders that preview itself, from the pinned
  bytes, in a short-lived sandbox of `OC8_AGENT_RUNTIME_IMAGE` with the
  network disabled -- only when `office` is in `OC8_AGENT_RUNTIME_FEATURES`
  and the image is the office image. The process that raises approvals (the
  API and the worker) therefore needs sandbox access: the Docker socket, or
  the runtime provisioner (the Docker Compose default). The provisioner must
  allow `OC8_AGENT_RUNTIME_IMAGE` with the network disabled (the bundled one
  does, from the same setting). The sandbox spec gained the egress value
  `"none"`, which an older provisioner rejects: deploy the backend and the
  provisioner together. A render that fails or times out leaves the card
  without a preview; it never blocks the decision. New settings (set them in
  the backend and worker environment; on Docker Compose through an override
  of `x-backend-env`):
  `OC8_RUN_TOOL_FILES_MAX_BYTES` (default `26214400`, 25 MiB -- one file of
  the largest size: fetched files one tool response writes into
  `/workspace/input/`; a file past it stays a run file and the agent is told
  to fetch it again on its own),
  `OC8_RUN_WORKSPACE_FILES_MAX_COUNT` (default `100`) and
  `OC8_RUN_WORKSPACE_FILES_MAX_BYTES` (default `209715200`, 200 MiB: files an
  isolated run may hand back from its workspace for an upload),
  `OC8_PREVIEW_RENDER_ENABLED` (default `true`),
  `OC8_PREVIEW_RENDER_TIMEOUT_S` (default `60`) and
  `OC8_PREVIEW_RENDER_CONCURRENCY` (default `2`, renders at once per process).
  An in-process agent can still fetch a file; it is kept as a file of the
  run, and the result says so instead of naming a `/workspace` path.
  Also check, before you enable this:
  - **Rebuild or re-pull the isolated runtime images.** The shell that hands
    a `/workspace` file over by its path is baked into the image; an image
    pinned at 0.43 passes the path on unchanged, and oc8 refuses the call.
  - **Kubernetes: previews need the provisioner.** The API pods must reach
    the runtime provisioner, and the provisioner must map the egress value
    `"none"` to deny-all, DNS included (a NetworkPolicy with no egress rule).
    Verify both before you add `office` to `OC8_AGENT_RUNTIME_FEATURES`:
    without sandbox access every render fails and each card shows "Preview
    not available".
  - **The hand-back cap counts every file handed over.** A file the shell
    hands back for a call that is then denied or refused still counts
    toward `OC8_RUN_WORKSPACE_FILES_MAX_COUNT` / `..._MAX_BYTES` for that run.
  - **Pod memory.** One `/tools` response carries up to
    `OC8_RUN_TOOL_FILES_MAX_BYTES` of fetched files (base64-encoded, so about
    a third more on the wire), held in memory while it is built. Size the API
    pods' memory for that per concurrent isolated run.
- **Upgrading to 0.43.0:** no migration. The `microsoft365` and
  `google_workspace` capas (1.4.0) ship four document skills each -- Word
  documents, Excel workbooks, PowerPoint decks and PDF files -- that create,
  edit, check and convert office files. They run their scripts in the run's
  container and need the office image. To turn them on, set
  `OC8_AGENT_RUNTIME_IMAGE=ghcr.io/oc8-ai/agent-isolated-office`,
  `OC8_AGENT_RUNTIME_MEM_LIMIT=2g`, `OC8_AGENT_RUNTIME_CPU_LIMIT=2`,
  `OC8_AGENT_RUNTIME_PIDS_LIMIT=512`, `OC8_SANDBOX_USER=1000:1000`
  (recommended) and `OC8_AGENT_RUNTIME_FEATURES=office` (see *Prebuilt agent
  runtime images*). They are then assigned automatically to every agent of a
  department holding that capa's tools that runs on the isolated runtime
  (never to an in-process agent or Oscar, and never back onto an agent
  whose admin switched one off). Without `OC8_AGENT_RUNTIME_FEATURES=office`
  nothing changes for existing agents: a document skill reaches an agent
  only when an admin assigns it explicitly. On an image without the office
  toolchain such a skill still answers questions about a document from its
  extracted text, and tells the person the deployment lacks the office
  runtime instead of delivering a degraded file. An isolated run's first
  leg now finds the files of the conversation it answers (only that chat's,
  only the branch it answers, only on its owner's turn) and the agent's
  Instructions files under `/workspace/input/`, original bytes, newest
  first, up to `OC8_RUN_INPUT_MAX_FILES` (default `20`) files and
  `OC8_RUN_INPUT_MAX_BYTES` (default `104857600`, 100 MB); what does not fit
  is left out and named to the agent. `.pptx` is now an allowed attachment
  type, both for chat uploads and for files an agent writes to
  `/workspace/output/` -- before, a deck an agent made was dropped with a
  warning. The slides' text is extracted like a document's.
- **Upgrading to 0.42.0:** web access now asks a person. Every agent,
  Oscar included and whatever its autonomy, asks before its first
  `fetch_url` to each new host of a run and before its first `web_search`
  of a run; that covers scheduled, triggered, webhook and delegated runs
  too. A run that reaches a new host waits on an approval card until
  somebody approves it, so **an unattended research agent now parks on its
  first web call** where it used to fetch and search on its own: tell the
  people who run such agents, and watch their approval queue after the
  upgrade. Once approved, later fetches to that host (or later searches)
  pass for the rest of that run. A host is exact (`example.com` does not
  cover `sub.example.com`). A redirect may move between `example.com` and
  `www.example.com` under one approval; a redirect to a host nobody
  approved is not followed -- the fetch ends with an error naming that
  host, and the agent has to call `fetch_url` on it directly, which then
  asks. Nothing asks when the person in a chat approved it themselves:
  a host they wrote in their own message, or a search on an Oscar message
  they sent with **Web** on. A call the tool would refuse anyway (the
  agent's web search switched off, a restricted run, the per-run search or
  per-turn page limit reached, a page Oscar is not offered) is
  refused without a card. A card raised on a chat turn a member wrote
  themselves -- with Oscar or with any agent -- is that person's own
  card, decided first by them in the chat; there, and only there,
  **Always allow** makes a standing rule for that one host (or for web
  search), for that agent and person. For an agent that works in a
  department, that department's approvers are asked next, once the person
  approved, exactly as for a direct write a department's policy holds; a
  rule answers only the person's card, never that department stage.
  Oscar's web cards, and a personal agent's in its owner's own chat, are
  the person's alone. A person's own web card also reaches their own bound
  messenger, and nobody else's, where only they can approve or reject it
  once (no **Always allow** there); their other cards never go to a
  messenger. Cards on every other run stay with the agent's
  department approvers and offer no rule, so a scheduled agent's web
  cards need approving on each run. Migration 0152 adds the nullable
  column `tool_allow_rule.scope` and widens the live-rule unique index by
  it; existing rules keep their meaning (the whole tool). A
  downgrade deletes every rule that has a scope (all "always allow <host>"
  and "always allow web search" rules) before it drops the column. On
  Kubernetes the isolated runtime now asks the provisioner for
  `egress="restricted"`: a provisioner that enforces it must still let the
  run reach `OC8_INTERNAL_BASE_URL`, or no isolated run starts its work
  (Docker ignores it; the `oc8_agents` network was internal already). A
  new image, `ghcr.io/oc8-ai/agent-isolated-office`, adds LibreOffice,
  poppler, fonts and the document libraries for the document skills; with
  it, raise the sandbox limits, which Docker Compose now passes through:
  `OC8_AGENT_RUNTIME_MEM_LIMIT=2g`, `OC8_AGENT_RUNTIME_CPU_LIMIT=2`,
  `OC8_AGENT_RUNTIME_PIDS_LIMIT=512` (defaults `512m`, `1`, `256`; see
  *Prebuilt agent runtime images*). An assigned skill's own files are now
  in the isolated run's container under `/skills`.
- **Upgrading to 0.41.1:** no migration. The full-text half of the knowledge
  search found nothing for a question written as a sentence: it required a
  chunk to contain every word of the question, so an invoice number or an
  article code was found only when it was typed alone. A question of up to
  three words is still searched as written; a longer one is searched for its
  exact terms (words with a digit, words in capitals, quoted phrases), any of
  them, and skips full text when it has none.
- **Upgrading to 0.41.0:** no migration. The in-process engine opens a run's
  MCP sessions concurrently instead of one after the other, and starts them
  before the knowledge search and memory recall so the handshakes overlap
  them. A session started with a shared service account is kept open after
  the run and lent to the next run of that connection (at most two idle per
  connection, each lent to one run at a time, pinged before reuse, replaced
  after 30 minutes, after 10 idle minutes, after a failure below the tool
  level, or when the connection's settings or secret change). A session
  started with a person's account is never kept and closes with its run, as
  before. Expect a worker to hold a few idle MCP bridge processes.
- **Upgrading to 0.40.0:** migration 0151 adds two tables,
  `copilot_member_skill` and `copilot_member_skill_choice` (row-level
  security and grants as for `chat_project`); nothing existing changes, and
  downgrading drops them with what people stored. Each person gets a skill
  set of their own for Oscar, in Oscar panel's **Skills** tab:
  organisation skills they switch on for themselves, and up to 30 skills
  they write. Both reach Oscar only in that person's own chats, on top
  of what an admin switched on for everyone. Routes, all for the caller
  only: `GET /copilot/skills`, `PUT /copilot/skills/organisation/{skill_id}`,
  `POST /copilot/skills/own`, `PATCH` and `DELETE
  /copilot/skills/own/{id}`. What a person writes is private: `GET
  /settings/copilot/personal-skills` (`settings:view`) answers the owner and
  the name only. The text is stored unencrypted like chat content, is part
  of a backup, and is deleted when the member is. Which organisation skills a
  person may choose is the organisation's setting (`GET`/`PUT
  /settings/copilot`, `personalSkillChoice`): `released`, the default, means
  only skills an admin released (`PUT
  /settings/copilot/skills/{skill_id}/release`), `all` every skill. Whoever
  may choose a skill can read its text through Oscar. A chosen organisation skill
  follows its current version, and its required systems are not checked
  against a department frame (as for Oscar's own skills).
- **Upgrading to 0.39.0:** no migration. An admin can give Oscar
  skills: Settings → General → Oscar lists the organisation's skills with a
  switch each (`GET /settings/copilot/skills`, `PUT
  /settings/copilot/skills/{skill_id}` with `{"enabled": bool}`;
  `settings:view` / `settings:manage`). On assigns the skill's current
  version to Oscar's agent, off removes the assignment; nothing is
  switched on by the upgrade. From 0.39.1, `PUT /settings/copilot/skills`
  with `{"enabled": bool, "skillIds"?: [...]}` switches the named skills, or
  all of them, at once and answers the list. A skill's required systems are not checked
  against a department frame for Oscar, on assignment or when a
  published version moves assignments: it reaches a system only through the
  person it acts for, call by call.
- **Upgrading to 0.38.0:** no migration. An agent with several knowledge
  bases answers sooner: one search embeds the question once per embedding
  model instead of once per base, and a base of 1,000 chunks or more is
  searched through the vector index instead of being read whole (measured on
  8 bases of 10,000 chunks: about 1.0 s before, 0.2 s after, per search --
  at the start of every run and on every `search_knowledge`). What a search
  finds is unchanged; where the index returns fewer candidates than asked
  for, the base is read whole as before. A local embedding model is now kept
  loaded for 30 minutes after a call (`OC8_OLLAMA_EMBEDDING_KEEP_ALIVE`,
  Ollama's own `keep_alive`; empty restores Ollama's five minutes), so the
  first question after a pause no longer waits for it to load -- the model
  stays in memory that long. The capa folders (`OC8_CAPAS_PATH`) are no
  longer read and validated again every five seconds: after that time they
  are compared by file size and modification time, and read again only when
  something under them changed. Every agent run and many requests paid for
  that scan (about 0.2 s for 300 capas on a local disk, a second on a slow
  mount), during which the process answered nothing else. A capa changed on
  disk is still picked up within five seconds. A run's step list shows how long the run
  prepared before its first model call and how much of that was the
  knowledge search (in-process runs; from half a second). The run's first
  `stepTimings` entry carries `prepareMs`, `knowledgeMs` and `memoryMs`.
- **Upgrading to 0.37.0:** no migration. The demo seed (`OC8_DEMO=true`)
  shows the current product: current models with an "Auto" model Oscar
  runs on, oc8 AI Echo and Sierra as its tiers, a team of six people, 30 days
  of usage per person (some of it after hours), the chat and mail capas, and
  example Oscar chats for the demo admin. With `OC8_DEMO_OPAAS_API_KEY` set
  (read by the `migrate` service only), the seed stores the key as the demo
  company's credential and Auto, Oscar and every agent on Auto answer
  live; every visitor of a hosted demo then spends tokens on that key. Under
  `OC8_ENV=dev` the demo admin is now seeded without a password when
  `OC8_DEMO_PASSWORD` is empty, so dev-login can pick them. The seed only runs
  on an empty database: to bring an existing demo up to date, run
  `docker compose run --rm migrate oc8 seed --reset` with the same `-f`
  files the demo runs with (this deletes every row of the demo instance).
  Run it in `migrate`, not `backend`: only `migrate` is given the key. Outside the demo, `GET /handoffs` now also answers
  `createdByName` (the agent's or person's name, "Flow" for a flow step),
  `GET /usage` takes `group_by=provider` (spend per provider that billed it,
  which the Costs overview now shows instead of each agent's own provider),
  and the Models page names the agents behind each model and price row.
- **Upgrading to 0.36.0:** no migration. A new capa, `community_bot`, is
  available under Capas: an agent template for a bot on Discord, Slack or
  both (see [Community bot](user/integrations/community-bot.md)); nothing
  changes until an organisation installs it. Hiring from a template can now
  set the settings of the template's triggers: `POST /capas/{id}/instantiate`
  and `POST /personal-department/agents` take an optional `triggerSettings`
  list and answer with `triggersOff` (the triggers created switched off
  because their settings are not enough to listen with yet; such a trigger
  carries `lastSkipReason = "settings_incomplete"` and cannot be switched on
  before its settings are complete). `POST /capas/{id}/instantiate` also takes
  `connection` and `optionalConnections` for a department template that
  connects to capas, and now answers `{"agentId", "triggersOff"}`. The
  template lists gain `config` on each trigger and, for department templates,
  `connectionsAny`, `connectionsSeveral` and `connectionsOptional`; a new
  route, `GET /trigger-events/{source}/{type}/options/{key}`, reads a trigger
  setting's choices through a login before the agent exists. Existing
  templates are hired exactly as before: a request without the new fields
  does what it did, and `personal_mail_assistant`, `helpdesk_support_agent`
  and `crm_vertrieb_agent` are unchanged. Two differences for template
  authors, for personal templates as well: a template trigger whose settings
  are well-formed but refused as a whole -- a required value missing, or
  **any** refusal by the capa's own settings check (`check=`) -- used to
  fail the hire and is now created switched off; and a template's
  `narrowing` entry for a connection it names (`connections_any`,
  `connections_optional`) is now left out when that connection was not
  chosen at hire. A department hire is recorded in the audit log as
  `agent.created` (or `agent.hire_requested`), like every other hire.
- **Upgrading to 0.35.0:** migration 0150 adds the nullable column
  `trigger.name` and replaces the unique index `uq_trigger_polled_event` by
  the plain index `ix_trigger_polled_event`: an agent may now have several
  triggers on one polled event (at most 10). Both are catalogue-only changes;
  no row is rewritten. Downgrading past 0150 restores the unique index and,
  because the older revision cannot hold them, **deletes all but the oldest
  trigger of an agent on the same event**. Existing triggers keep working
  without a data migration: settings a capa added read as their defaults.
  Two new capas, `discord` and `slack`, are available under Capas; nothing
  changes until an organisation installs one. `email` 1.3.0 adds two optional
  filters to its trigger and offers the mailbox's folders; `google_workspace`
  and `microsoft365` are 1.3.1. Organisations with these capas installed see
  the update under Capas as usual. A run started by a polled trigger now
  names its source in the task text (`<App>: <event> via <login name>`); a
  consumer that parsed the old `--- Incoming event …: <label>` line has to be
  adjusted. The API gains `name` on a trigger, the setting fields `kind`,
  `help`, `required`, `options`, `optionsFrom` and `maxItems` on
  `GET /trigger-events`, and
  `GET /agents/{id}/trigger-events/{source}/{type}/options/{key}`; a
  trigger's `eventConfig` may now hold booleans and lists besides strings.
  A passed connection test may carry `label` (who the login is). **Restricted
  content and outgoing messages:** core has no rule that stops a run holding
  restricted material from sending a message through a tool -- not for mail
  (as before) and not for the new chat capas; restricted content decides the
  model and web search only. Give agents that can read restricted knowledge
  the preset that asks for approval before posting or sending.
- **Upgrading to 0.29.0:** migration 0149 adds two nullable columns to
  `token_usage_record` (`raw_tokens_in`, `raw_tokens_out`), without a default
  and without a backfill, so no row is rewritten and the table is locked only
  for the moment of the change. Downgrading past 0149 drops the two columns,
  and with them the provider's counts of every weighted call: their cost
  would then be computed from the weighted numbers. Nothing counts differently unless a
  deployment registers token weights (see *Giving agents a model*). The usage
  export gains the columns `rawTokensIn` and `rawTokensOut` after `tokensOut`;
  a consumer that reads the CSV by position has to be adjusted. A streamed
  call through the LLM gateway that a fallback model answered is now recorded
  under that model, not the agent's first one.
- **Upgrading to 0.28.0:** no migrations. Every agent other than Oscar
  now has web search on all of its runs — scheduled and triggered ones
  included — when the organisation has a search provider. With Docker Compose
  that is the bundled SearXNG since 0.27.0, so after this update existing
  agents can search without anyone having switched anything on. To change
  that: switch **Web search** off on an agent's Configuration tab and publish
  the agent (per agent), choose **Off** under Settings → Web search (the whole
  organisation), or set `OC8_WEB_SEARCH_PROVIDER=off` (the platform default).
  Oscar is unchanged: it searches only on a message with **Web** on.
  Agents on the nanoclaw, Claude Code, Codex and OpenCode runtimes still have
  no `web_search`. Each run may search up to six times, and frequent
  schedules or triggers add up: a paid provider bills for it, and the search
  engines behind the bundled SearXNG may slow down or block your server. Only
  knowledge classified as restricted keeps a run from searching, so an
  unattended agent may put text from a trigger's payload or a connected
  system into a query. Switch web search off for agents that do not need it
  or that handle such data. The composer's Web switch now shows in Oscar's chat
  only; in another agent's chat that agent's own setting decides.
- **Upgrading to 0.27.0:** no migrations. The Docker Compose stack now starts a
  `searxng` container and uses it as the default web search, so Oscar's
  Web switch appears for every organisation that has not chosen a provider.
  A default you already set in `.env` is kept. To stay without one, set
  `OC8_WEB_SEARCH_PROVIDER=off` and start with `--scale searxng=0` (see
  *Web search*). Helm installations are unchanged.
- **Upgrading to 0.25.0:** no migrations, no ordering constraint. Three
  things behave differently:
  - **Auto picks the tier from the current turn.** An *Auto* model used to
    send every Oscar chat turn to its strong tier (the system prompt and
    the tools on offer counted). It now judges what the person wrote this
    turn, so short questions go to the fast tier and cost less, and only
    requests to analyse or compare, images and long pasted input go higher;
    see *Oscar's chat turns* above. Expect the split of usage between
    your tier models to shift towards the fast one. Agents on Auto are judged
    by their task text in the same way, and the tier each agent had learned
    is forgotten once (it was "strong" for all of them); chat turns no longer
    use or change a learned tier at all. If answers get worse for a kind of
    question, turn on *Cascade verify* for the Auto model (it moves a weak
    answer up one tier) or point the fast tier at a stronger model.
  - **A model that goes silent is given up** and the model's fallbacks are
    tried: after 45 s of silence in the middle of an answer, after 90 s
    without a first piece, and after 180 s without one for a local model or a
    model that thinks (`OC8_MODEL_STREAM_STALL_SECONDS`, default `45`; it was
    three minutes throughout). Raise the value, or set `0`, if a model of
    yours needs longer.
  - **Cards are for things worth looking at.** Agents used to be told to
    show every figure as a card; a single figure or a one-line fact is now
    answered in text, and a table with several rows, a chart or a record
    still gets its card. Answers to short questions arrive a step sooner.
  - **Helm chart 0.13.0** adds `oc8.modelStreamStallSeconds`.

  For deployments that embed oc8: new organisations can get a default Auto
  model through `set_default_auto_tiers` (see *Giving agents a model*).
- **Upgrading to 0.24.0:** deploy or restart the `ingestion-worker` before the
  API (`backend`). From 0.24.0 a chat's large files are indexed as jobs on the
  shared ingestion stream, and an older ingestion worker cannot run them.
  `docker compose up -d --build` replaces both at once; with Helm or any
  rolling rollout, update the ingestion workers first. Two recording changes
  come with it: usage of a plugin-provided model (chat titles, chat
  checkpoints, the LLM gateway) is recorded under the plugin's provider name
  from 0.24.0, where older rows carry the adapter's name -- a report grouped
  by provider splits the upgrade month between the two. And a model's context
  window must be at least 4096 tokens when it is saved; a row saved earlier
  with a smaller one keeps working as stored (the harness reads it as is), so
  set it again or clear it to use the default. This release also adds
  migrations 0136-0148 (chat message trees, chat knowledge bases, chat file
  index status, chat message digests, chat checkpoints, always-allow tool
  rules, queued-message delivery, hybrid knowledge search, audit run/chat
  indexes, token usage per member, an audit index for answer feedback
  (0146), the Web choice of a queued message (0147, `run_input.web`) and
  temporary chats (0148, `chat_session.temporary`)). `docker compose up -d --build`
  applies them through the `migrate` service. Two of them take longer on big
  instances:
  - 0143 rewrites `kb_chunk` once (a generated full-text column); expect a few
    minutes on large knowledge bases. The rewrite holds an exclusive lock on
    `kb_chunk` for its whole duration, so knowledge search and ingestion wait
    until it is done: plan it for a quiet moment. It then builds a full-text
    (GIN) and a vector (HNSW) index on `kb_chunk` concurrently; reads and
    writes keep going during those two builds, but the migration runs longer.
  - The HNSW index is only built on pgvector 0.8 or newer (older versions
    lose rows from a filtered vector search); without it, vector search stays
    an exact scan, as before. Upgrading the Postgres image does not upgrade
    the extension in an existing database: run
    `ALTER EXTENSION vector UPDATE;` in the oc8 database after the image
    upgrade and before 0143 runs to get the index. If 0143 already ran
    without it, update the extension and build the index by hand:
    `CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_kb_chunk_embedding_hnsw ON
    kb_chunk USING hnsw (embedding vector_cosine_ops);`, then restart the
    backend processes so retrieval picks up the new pgvector version.
  - 0144 builds two audit-log expression indexes concurrently (run and chat
    filters), 0145 one token-usage index, 0146 one audit-log index for
    answer feedback and 0148 one partial `chat_session` index for temporary
    chats; writes are not blocked.

  There is no worker-order constraint beyond the ingestion workers first.

  Also new in 0.24.0:
  - **Web search, Python in the chat, speech:** see *Web search*, *Running
    Python in the chat* and *Dictation and reading answers aloud* above. The
    frontend image build now downloads the Pyodide files (or reuses a vendored
    copy, for air-gapped builds); `OC8_SKIP_PYODIDE=1` builds without them.
  - **A new response header part:** the app's pages are served with
    `frame-src 'none'; child-src 'self' blob:` in their Content-Security-Policy
    (next to `frame-ancestors`): the app frames nothing but sandboxed
    previews, so no frame may load a URL. An edition or a reverse proxy that
    frames a URL inside oc8's pages must widen `frame-src` for it.
  - **Service worker caching:** `/sw.js` now also caches the hashed program
    files under `/assets/` (never API answers, chats or files) and is served
    with `Cache-Control: no-cache` so a new worker reaches people at once. A
    proxy in front must not cache `/sw.js` longer. Signing out clears the
    cache.
  - **Helm chart 0.12.0** adds `oc8.webSearch.*`, `oc8.docsUrl` and
    `oc8.assistantChatMaxSteps`.
  - **Oscar chat turns take at most 25 steps** (was 200, the agents'
    budget), and every turn ends with an answer; see *Oscar's chat
    turns* above (`OC8_ASSISTANT_CHAT_MAX_STEPS`, `OC8_DOCS_URL`). A turn that
    ran out of steps is marked `ended_reason: "step_limit"` on its run; its
    reply is Oscar's last answer, no longer "Reached step limit.".
  - **Two reminders reach every agent run:** with 3 steps left a run is told
    so (an agent's run: finish, or summarise what is done; a chat turn:
    answer next), and a run that calls one reading tool in 4 steps in a row
    with different arguments is asked whether these are rewordings of one
    lookup. Writes are never counted, so a bulk update is not nudged.
  - **`fetch_url` changed for every agent:** a page comes back as its text
    (HTML is stripped) and at most 7 500 characters of it, and a search
    engine's result page (Google incl. News and Scholar, Bing, DuckDuckGo,
    Yandex, Kagi, Yahoo, Ecosia, Startpage, Brave), or a redirect to one, is
    refused -- searching
    is `web_search`'s job; other pages on those domains (e.g. Google's
    developer docs) are read. Oscar's chat turn reads at most 5 pages,
    and is offered `fetch_url` only when Web is switched on or the person's
    message or an active skill names a link. An agent whose instructions
    relied on reading raw HTML now gets the page's text.
- **The four backend processes** are one image with different commands:
  `backend` (uvicorn), `worker`, `ingestion-worker`, `scheduler`. Scale or
  restart them independently with `docker compose restart <service>`.
- **Database connections:** each of these processes opens at most 15 connections
  to Postgres for its work (a pool of 5, and up to 10 more under load), and at
  most 2 beside them for renewing sign-ins at Microsoft, Google and the like.
  Those 2 are open only while a sign-in is renewed. So plan 17 per process: 68
  for the four of this stack, and 17 for each further worker or replica. The
  `max_connections` of Postgres (100 unless you change it) must cover that and
  what else uses the database.

## Deliberate limits

This stack is for testing, and skips what production needs:

- **dev-login is an unauthenticated admin bypass, and it is off by default.**
  `.env.example` ships `OC8_ENV=prod`, so `POST /api/v1/auth/dev-login` 404s
  and the only way in is real password auth (`/auth/setup` then `/auth/login`).
  Setting `OC8_ENV=dev` (or using the `docker-compose.dev.yml` override, which
  sets it for you) re-enables dev-login: it then mints an `org_admin` token for
  the seed tenant for *anyone who can reach it*, and Caddy exposes it. Only do
  that for a local demo, and never on a publicly reachable host — if you do,
  restrict it at the network layer too (firewall, VPN, or bind the published
  port to a private interface, e.g. `OC8_HTTP_PORT` published as
  `127.0.0.1:8090:80` behind your own proxy).
- **Weak internal credentials, not exposed.** The `oc8_app`/`oc8_migrate`
  database roles use the password `oc8` (fixed by `backend/docker/init-db.sql`).
  This is acceptable *only because* Postgres and Redis have **no port
  mapping** in this compose — they are reachable only on the internal Docker
  network, and Caddy is the sole exposed service. The credentials that a
  network attacker could reach — `OC8_JWT_SECRET`, `OC8_SECRET_KEK`, the
  Postgres superuser — are required (`:?`) and generated per the setup above,
  never defaulted. For production you would additionally rotate the role
  passwords.
- The Docker-socket mount on `backend`/`worker` is **root-equivalent** on the
  host.
- No forced TLS (http by default), no secrets manager (secrets live in `.env`),
  no HA, no backups, no OpenTelemetry collector (OTLP export is disabled by
  default; point `OTEL_EXPORTER_OTLP_ENDPOINT` at a collector and set
  `OTEL_SDK_DISABLED=false` to use it). With it on, the text of a database error
  goes to the collector, and it can quote what was to be stored, such as the
  subject of a member's own mail. So can the log. The values given to a statement
  are in neither, nor in the log with `OC8_LOG_SQL`, which has the statements only.
- The agent sandbox pulls its image at run time and starts sibling containers on
  the host — a standard docker-out-of-docker arrangement, fine for
  straightforward runs but not isolated the way a production runtime would be.
