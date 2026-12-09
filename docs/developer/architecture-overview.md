# Architecture Overview

## The microkernel principle

oc8 is built as a **microkernel**: a small, generic core plus everything
else as capas. This is the single most important structural rule in the
codebase, and it exists to answer one question consistently: *where does
this code go?*

- **Core** provides mechanisms and stable extension points — the agent run
  loop, tool dispatch, the authorization decision point, the approval
  workflow, the capa loader and contribution registry, connections,
  secrets, multi-tenancy. Core **names no specific product and assumes no
  specific use case.**
- **Capas** carry everything specific — every integration (Microsoft 365,
  Google Workspace, Odoo, an S3 bucket), every business scenario (a sales
  department, a helpdesk agent), every guardrail preset tuned to a real
  workflow.

The test for any change: *is this a generic mechanism, or is it specific to
a piece of software or a use case?* Mechanism → core, as a neutral seam.
Specific → a capa.

Two real examples of that seam, straight from the code:

**`agent/tool_semantics.py`** decides where a tool call's monetary value
lives (for the approval threshold) and how to describe the record it
touched (for the live log) — without knowing anything about the systems
whose tools it's looking at:

> "The core must stay software-agnostic: it names no product, model, or
> field. But two things about a tool call ARE software-specific... A
> connection whose tools need that supplies a declarative spec in its
> config; the plugin that created the connection owns those specs, so all
> specifics live in the plugin (data), never here."

**`agent/outward.py`** enforces "at most one outward message per record per
task" — a real safety rule — without knowing what an outward message even
is for any given system:

> "The core does not know which tools reach a person — that is
> software-specific... A connection declares it:
> `[plugin.tool_pack.connections.config] outward_tools = ["post_message"]`.
> An empty declaration leaves the guard inert."

Same pattern in `channels/`, the package approval channels (Telegram,
WhatsApp) plug into: "Core defines the seam and owns the record. Which
messengers exist is a plugin question — nothing in this package names
one."

If you're writing a capa, this principle mostly shows up as a
constraint in the other direction: **core will never grow a special case
for your integration.** Whatever's specific to your system belongs in your
capa's manifest (as declarative data) or your capa's code — never as a
patch to a core module.

## Where a capa's code runs

A capa contributes to one of a handful of **registries** core already
knows how to call — it never gets ad hoc hooks into arbitrary core
internals. The three shapes most capas use:

- A **connector** contributes a `Connector` (knowledge-source ingestion) to
  the connector registry.
- An **MCP tool bridge** is launched as its own subprocess, speaking the
  Model Context Protocol; core talks to it exactly like it would talk to
  any external MCP server.
- A **runtime adapter** / **model adapter** / **approval channel**
  contribute an implementation of a core-defined protocol (agent runtime,
  LLM provider, approval delivery channel) to the matching registry.

See [Capa Types](plugin-types.md) for the full list and what each one
needs.

## How a capa's tools get called during a real run

This is the part most capa authors never have to think about, but it
explains *why* the manifest looks the way it does. The agent execution
loop (`agent/engine.py`) is, in one sentence: **trigger → assemble context
→ ask the model → for each tool call the model wants, authorize it, then
invoke it → feed the result back → repeat until the model stops.**

For a tool call against your capa's MCP connection, that expands to:

1. **Authorize.** The guardrail layer (`guardrails/runtime.py`) checks the
   tool call against the agent's rules ("Was darf er?"): whether the agent
   has the connection, the rules and basic setting, then the outer floor
   (admin limits, skill thresholds). Conditions compare the call's arguments
   and the values your capa declares (`value_spec`,
   `guardrail_attributes`). The verdict is run on its own, a
   human-in-the-loop approval, or refused. See
   [Guardrails & Permissions](guardrails-and-permissions.md).
2. **Invoke.** Core calls your MCP bridge (a subprocess, launched with the
   `command`/`args`/`env`/`secret_env` your `tool_pack.toml` declares) or
   your in-process connector, and gets a result back.
3. **Classify the result.** `tool_semantics.py` and `outward.py` (above)
   read your connection's `value_spec`/`focus_spec`/`outward_tools` — pure
   data your capa declared — to decide what to show in the live log and
   whether this call counts as "reaching a person."
4. **Audit and meter.** Every tool call is appended to the immutable audit
   trail and metered against the tenant's token budget, regardless of
   which capa it belongs to.

None of this is something your capa's code implements — it's why the
manifest asks for `outward_tools`, `value_spec`, and guardrail fields as
*data* instead of asking your code to implement authorization or logging
itself. Write your connector or bridge to do the actual work; describe the
rest declaratively.

## Multi-tenancy, briefly

Every tenant-scoped database table is protected by Postgres row-level
security, driven by a single transaction-local setting
(`app.tenant_id`) that a bound session sets once per transaction. Tables
default to **fail-closed**: no `tenant_id` set means no rows, not "return
everything." As a capa author you don't interact with this directly —
your connector code runs inside whatever tenant-scoped session core hands
it — but it's worth knowing that tenant isolation is enforced at the
database layer, not by an `if tenant_id ==` check scattered through
application code.

## Seams for a deployment that embeds oc8

A capa extends what a tenant can do. A few things only the *deployment*
knows -- a hosted offering knows each organisation's plan and which models it
hosts; Community knows neither. For those, core has a small provider seam: a
Python callable the deployment registers at startup, in every process that
needs it. With none registered the feature is simply absent.

| Seam | Registers | Asked when |
| --- | --- | --- |
| `oc8.licensing.set_plan_info_provider` | `async (tenant_id) -> PlanInfo \| None` | the Copilot's `platform_info` tool answers a plan question |
| `oc8.modelrouter.auto_defaults.set_default_auto_tiers` | `async (tenant_id) -> AutoTierDefaults \| None` | an organisation is created (`create_tenant`) |

| `oc8.metering.set_model_token_weights` | `{model id: weight}` (a mapping, not a callable) | a model call is booked (`record_usage`) |

The two providers follow the same rules: the provider gets 3 seconds; a slower call or one
that raises is logged with the organisation's id and treated as "nothing
known" -- it never fails the turn or the creation.

### Default Auto tiers

```python
from uuid import UUID

from oc8.modelrouter.auto_defaults import (
    AutoTierDefaults,
    DefaultTierModel,
    set_default_auto_tiers,
)


async def default_tiers(tenant_id: UUID) -> AutoTierDefaults | None:
    return AutoTierDefaults(
        tiers={
            "fast": DefaultTierModel(provider="my_provider", model="small"),
            "balanced": DefaultTierModel(provider="my_provider", model="medium"),
            "strong": DefaultTierModel(
                provider="my_provider",
                model="large",
                display_name="Large",
                supports_vision=True,
                context_window=200_000,
            ),
        },
        use_for_copilot=True,
    )


set_default_auto_tiers(default_tiers)
```

The provider only names the models. Core creates the rows
(`ensure_default_auto(db, tenant_id)`): one model per tier and one *Auto*
model that routes between them, checked by the rules the models API applies
-- `provider` must be one the organisation may use (built in, or from a
plugin enabled for it; the built-in provider plugins are enabled before the
provider is asked), locality `cloud` or `local`, a context window of at
least 4096 tokens when one is given, and at least one of `fast`, `balanced`,
`strong`. Defaults that break a rule create nothing and are logged. No key is
stored: each model resolves its key as any model does (the organisation's
own, else the platform's).

What an admin set up is never overwritten. An organisation that already has
an Auto model is skipped before the provider is asked; a chat model it
already has for a tier's provider and model is used as it is; and
`use_for_copilot` makes the new Auto model the Copilot's only when no model
was chosen for it yet and at least one tier can be called right now (its
key is there). Without a usable key the models are still created, unflagged,
and the log says so.

The provider is awaited inside the transaction that creates the organisation,
before that transaction commits. Answer from the id you are given and your
own data; do not look the organisation up through a database session of your
own -- it is not visible there yet. Calls for one organisation are serialised
by an advisory lock, so a backfill running next to a creation cannot create a
second Auto model. As with a model added on the Models page, no audit event
is written for the created rows.

`create_tenant` calls `ensure_default_auto` for every new organisation. For
organisations that existed before, call it yourself, inside a transaction of
a session that may write that organisation's rows -- it adds and flushes, and
leaves the commit to you. It creates an Auto model for any organisation that
has none, so run such a backfill once, not on a schedule: an admin who
deleted the Auto model on purpose would get it back.

### Re-applying the default Auto tiers

```python
from oc8.modelrouter.auto_defaults import refresh_default_auto

result = await refresh_default_auto(db, tenant_id)
# "created" | "updated" | "unchanged" | "skipped"
```

It asks the registered provider and, like `ensure_default_auto`, adds and
flushes inside a savepoint under the same advisory lock, never raises, and
leaves the commit to you. `POST /admin/tenants/{tenant_id}/default-auto`
(service bearer, see [Deploying](../DEPLOY.md#giving-agents-a-model)) runs it
in a session bound to the organisation and commits.

- No Auto model yet: the default one is created, as by `ensure_default_auto`
  -> `"created"`.
- An Auto model core created and nobody edited since: its tiers are set to
  the provider's -> `"updated"`, or `"unchanged"` when they already were.
  Tier models the organisation lacks are created; none is deleted; the
  Copilot flag and the Auto model's other settings are not touched.
- Anything else -> `"skipped"`, and nothing is written: no provider, no
  answer from it (none, an error, more than 3 seconds), refused defaults, or
  an Auto model that is an admin's. `refresh_default_auto_outcome(db,
  tenant_id)` returns the same result with the reason code
  (`provider_missing`, `provider_none`, `provider_error`, `provider_timeout`,
  `admin_owned`, `several_autos`, `refused`, `db_error`); the route passes it
  on as `reason`, and it is logged.

The Auto model is read again and locked after the provider answered, so an
edit an admin saves in the meantime is kept. An Auto model an admin deleted
is created again by a refresh: nothing records the deletion.

Core knows its own Auto model by a marker in the model's params:
`"defaults": {"created_by_defaults": true, "hash": "<sha256>"}`, the hash
over the tiers it applied (per tier: the tier model's id, provider and model
id). The models API removes the marker on any edit of the Auto model, and a
tier model pointed at another provider or model no longer matches the hash.
A default Auto model created before 0.29.0 has no marker and is treated as
an admin's: whether it was changed since cannot be known.

### Token weights

```python
from oc8.metering import get_model_token_weight, set_model_token_weights

set_model_token_weights({"large": 3.0, "medium": 1.5})
get_model_token_weight("large")  # 3.0
get_model_token_weight("small")  # 1.0 -- not registered
set_model_token_weights(None)    # clear
```

`record_usage` books `ceil(tokens * weight)` in `tokens_in` / `tokens_out`
(each rounded up on its own) and, when the weight is not 1, the provider's
counts in `raw_tokens_in` / `raw_tokens_out`; at weight 1 those stay NULL and
the row is what it always was. Limits sum the counted columns; cost is priced
on `coalesce(raw_tokens_in, tokens_in)`. Cached and saved token columns and
`platform_units` are never weighted.

The key is `ModelConfig.model` of the model that answered, matched exactly.
A weight must be a finite number from 1 to 1000 (`ValueError` otherwise, and
the previous registration stays). The mapping is copied and replaces the
whole registry. It is process-wide: register it in every process that books
usage -- API, worker and LLM gateway. A usage record that names the Auto
model itself (which no runtime writes) counts at the highest registered
weight and is logged.

A weight is only a control where the deployment decides which models an
organisation can use: the same model added under another id or provider
counts once. The per-run token limit counts the provider's tokens. A budget
set in money is converted with the reference model's weight
(`convert_dollars_to_tokens`), so it still allows about the amount entered.

## Next

- [Capa Types](plugin-types.md) for the full type/folder table.
- [Tutorial: Your First Capa](tutorial-first-plugin.md) to build one.
- [Contributing → Architecture](../contributing/architecture.md) if you
  want the same picture from the core-maintainer side, including the
  subsystem map and the loader/discovery mechanics.
