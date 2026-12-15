# Knowledge

**Route:** `/knowledge` · Content: `/knowledge/bases/$id/content`

## What it is

Shared (and private) **document memory** for agents: sources you ingest, bases
you organise, chunks agents can retrieve during a run.

## What it is for

- Ground agents in your policies, product docs, SOPs
- Keep sensitive material scoped (may force a local model)
- Separate “where files come from” from “what agents may search”
- Connect an **existing** Qdrant or Postgres/pgvector collection (query-only —
  no copy into oc8) via a vector-index capa and the Credentials page

## Where you are in the flow

```text
Connector capa → ★ Knowledge (sources → bases) → link to dept/agent → used in runs
Vector-index capa → ★ Knowledge (connect existing index) → same grants / retrieval
```

## Tabs

| Tab | Purpose |
|-----|---------|
| **Data Sources** | Ingest pipelines (connectors) |
| **Knowledge Bases** | Searchable collections agents attach to (ingested or remote index) |

## What you do here

1. Add or open a data source; wait for ingest — **or** create a base with
   “Connect existing vector index”, pick the capa, choose a Credential, and
   map collection/table fields.
2. Create or open a knowledge base; attach content (ingest path only).
3. On [Agents](agents.md) / department settings, grant KB access.
4. Test with a question that should retrieve a known chunk.

Secrets for remote indexes live under [Credentials](credentials.md) — never
paste API keys or database passwords into the knowledge base config.

A SharePoint or OneDrive source can **follow source permissions**, so each
document reaches only the people SharePoint lets read it. See
[Source permissions](knowledge-source-access.md).

Every data source and knowledge base has a **Logs** (“Protokoll”) section in
its drawer: each sync and permissions check, newest first, with when it ran,
whether the schedule or a person started it, its status, how long it took and
what it counted. A failed run shows its error, a partial one its warning, and
the header says when the schedule runs next (organisation timezone) or that the
source has no schedule. A base's log covers its own syncs and the permission
checks of the sources that feed it.

## Where work goes next

| Situation | Next |
|-----------|------|
| Source needs a connector | [Capas](capas.md) / [Integrations](../integrations/index.md) |
| Agent should use the KB | Agent Configuration / Memory |
| Retrieval looks wrong | Activity / Live Log for the run |
| A scheduled sync seems not to run | The source's **Logs** section |

## Related

- [Key concepts — Knowledge base](../key-concepts.mdx#knowledge-base)
- [Agents](agents.md)
- [Source permissions](knowledge-source-access.md)
