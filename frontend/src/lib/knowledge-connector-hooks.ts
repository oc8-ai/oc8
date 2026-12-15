// Connector-framework mutations (§11.2) for the knowledge-sources UI: create a
// data source, trigger a sync, and preview a source's discoverable items.
// Kept in a separate module from `hooks.ts` (not edited here) — invalidations
// below target the exact same query key `useDataSources` reads in hooks.ts
// (`keys.sources = ["knowledge", "sources"]`), so the sources list refreshes
// after create/sync.

import { useCallback, useEffect } from "react";
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { resolveTranslation, useLang, type Lang } from "@/lib/i18n";
import type { SourceAccessHint } from "@/lib/mock-data";

const SOURCES_KEY = ["knowledge", "sources"] as const;

// Ingestion is async: POST /sync returns a queued job immediately and the
// actual crawl/chunk/embed work happens on the worker. `useIngestionJob`
// polls GET /knowledge/jobs/{id} until the job reaches a terminal status —
// the refetchInterval below MUST stop polling at that point, or it would
// hammer the API forever.
export const JOB_TERMINAL_STATUSES = new Set(["succeeded", "partial", "failed"]);

export interface DataSource {
  id: string;
  kind: string;
  name: string;
  connected: boolean;
  lastSync: string;
  docCount: number;
  connectorType: string;
  // Non-secret connector config only -- a `credential`-typed key holds a
  // credential id, never a resolved secret value.
  config?: Record<string, unknown>;
  // What the last finished sync left out, by reason (`unsupported_type`,
  // `too_large`, `url_document`, ...), and the codes it noted for the admin.
  lastSyncSkipped?: Record<string, number> | null;
  lastSyncNotes?: string[] | null;
}

export interface IngestionJob {
  id: string;
  status: string;
  // Mostly counters (fetched/ingested/skipped/chunks/...), but a fatal
  // connector-level failure lands here as `error: string` (ingest.py's
  // `stats["error"] = fatal`) -- e.g. "unknown connector type: 's3'". A
  // `Record<string, number>` type silently dropped that string in practice.
  stats: Record<string, number | string>;
}

export interface ConnectorCatalogEntry {
  typeId: string;
  label?: string | null;
  description?: string | null;
  configSchema: {
    properties?: Record<
      string,
      {
        type?: string;
        title?: string;
        description?: string;
        default?: unknown;
        minimum?: number;
        maximum?: number;
        // Names a `credential_type` (e.g. "s3_api") this field resolves
        // through the unified credentials framework -- the field's value is
        // a `Credential` row's id, submitted in `config` as-is. Rendered as
        // a <CredentialPicker> instead of a raw input.
        credentialType?: string;
        // Marks the property holding the source's scope: a list of
        // `{id, label, kind}` picked in a <ScopePicker>, never left empty.
        "x-oc8-picker"?: boolean;
      }
    >;
    required?: string[];
  };
  requiresOauth?: string | null;
  // False when a source cannot be set up yet. `missing` says why: the
  // organisation has no active connection of a provider ("oauth:google"), or
  // the capa behind it waits for consent to a permission
  // ("consent:knowledge:write", granted on `capaId`).
  usable?: boolean;
  missing?: string | null;
  capaId?: string | null;
  // `label`/`description` and each config property's `title`/`description`
  // in every locale the contributing capa's `i18n/*.po` translates them into.
  // `useKnowledgeConnectors` resolves them for the current language.
  labelTranslations?: Record<string, string>;
  descriptionTranslations?: Record<string, string>;
  fieldTranslations?: Record<string, Record<string, Record<string, string>>>;
  // The connector hands over who may read each document, so its sources can
  // follow the source's own permissions.
  carriesAccess?: boolean;
  // It can read every held document's permissions again: turning following
  // on starts such a check right away.
  sweepsAccess?: boolean;
}

/** A catalog entry with its label, description and config field titles in
 *  `lang`, falling back to the English text the connector declares. */
export function localizeConnector(entry: ConnectorCatalogEntry, lang: Lang): ConnectorCatalogEntry {
  const fields = entry.fieldTranslations ?? {};
  const properties = entry.configSchema?.properties;
  return {
    ...entry,
    label: entry.label
      ? resolveTranslation(entry.label, entry.labelTranslations, lang)
      : entry.label,
    description: entry.description
      ? resolveTranslation(entry.description, entry.descriptionTranslations, lang)
      : entry.description,
    configSchema: properties
      ? {
          ...entry.configSchema,
          properties: Object.fromEntries(
            Object.entries(properties).map(([key, field]) => [
              key,
              {
                ...field,
                title: field.title
                  ? resolveTranslation(field.title, fields[key]?.title, lang)
                  : field.title,
                description: field.description
                  ? resolveTranslation(field.description, fields[key]?.description, lang)
                  : field.description,
              },
            ]),
          ),
        }
      : entry.configSchema,
  };
}

/** The `missing` prefix of a connector whose capa waits for a permission. */
export const CONSENT_PREFIX = "consent:";

export interface BrowseEntry {
  id: string;
  name: string;
  isFolder: boolean;
  size?: number | null;
  contentType?: string | null;
  kind?: string | null;
  note?: string | null;
  // An app entry's name in every locale its capa translates it into.
  nameTranslations?: Record<string, string>;
}

export interface BrowseListing {
  entries: BrowseEntry[];
  truncated: boolean;
}

// One folder of a connector, listed from a draft config before the source
// exists (POST /knowledge/connectors/{typeId}/browse). `path` "/" is the root;
// a child folder is browsed with its entry's id as the path.
export function useBrowseDraft({
  typeId,
  config,
  path,
  enabled = true,
}: {
  typeId: string;
  config: Record<string, unknown>;
  path: string;
  enabled?: boolean;
}) {
  return useQuery({
    queryKey: ["knowledge", "browse", typeId, config, path] as const,
    queryFn: () =>
      api.post<BrowseListing>(`/knowledge/connectors/${typeId}/browse`, { config, path }),
    enabled: enabled && !!typeId,
    retry: false,
    staleTime: 30 * 1000,
  });
}

// Grants a permission a capa deferred at enable (POST /capas/{capaId}/grant),
// e.g. `knowledge:write` before its connectors may feed a knowledge base.
export function useGrantCapaPermission() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ capaId, permission }: { capaId: string; permission: string }) =>
      api.post<{ pluginId: string; status: string; grantedPermissions: string[] }>(
        `/capas/${capaId}/grant`,
        { permission },
      ),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["knowledge", "connectors"] });
      // Mirrors `useAvailablePlugins`' key in `@/lib/hooks`: the grant
      // changes the capa's granted permissions there too.
      qc.invalidateQueries({ queryKey: ["plugins", "available"] });
    },
  });
}

export interface OAuthConnection {
  id: string;
  provider: string;
  accountLabel: string;
  status: string;
  // `authorization_code` (a person's sign-in), `client_credentials` (an app
  // login with a client secret), `client_certificate` (... with a certificate).
  grantType?: string;
}

export function useKnowledgeConnectors() {
  const { lang } = useLang();
  const select = useCallback(
    (entries: ConnectorCatalogEntry[]) => entries.map((entry) => localizeConnector(entry, lang)),
    [lang],
  );
  return useQuery({
    queryKey: ["knowledge", "connectors"],
    queryFn: () => api.get<ConnectorCatalogEntry[]>("/knowledge/connectors"),
    select,
  });
}

export interface VectorIndexCatalogEntry {
  typeId: string;
  label?: string | null;
  description?: string | null;
  configSchema: {
    properties?: Record<
      string,
      {
        type?: string;
        title?: string;
        description?: string;
        default?: unknown;
      }
    >;
    required?: string[];
  };
  credentialType: string;
}

export function useKnowledgeVectorIndexes() {
  return useQuery({
    queryKey: ["knowledge", "vector-indexes"],
    queryFn: () => api.get<VectorIndexCatalogEntry[]>("/knowledge/vector-indexes"),
  });
}

/** The deployment's embedding-model choices for a new knowledge base: its
 * configured default (OC8_DEFAULT_EMBEDDING_MODEL, which may be a cloud
 * `<provider>/<model>`) first, then the local ones. */
export interface EmbeddingModelChoices {
  defaultModel: string;
  models: string[];
}

export function useEmbeddingModels() {
  return useQuery({
    queryKey: ["knowledge", "embedding-models"],
    queryFn: () => api.get<EmbeddingModelChoices>("/knowledge/embedding-models"),
    staleTime: 5 * 60 * 1000,
  });
}

export function useOAuthConnections({ enabled = true }: { enabled?: boolean } = {}) {
  return useQuery({
    queryKey: ["oauth", "connections"],
    queryFn: () => api.get<OAuthConnection[]>("/oauth/connections"),
    enabled,
  });
}

export function useCreateSource() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: {
      connectorType: string;
      name: string;
      config: Record<string, unknown>;
      kbId: string;
      classification?: string;
      oauthConnectionId?: string;
    }) => api.post<DataSource>("/knowledge/sources", body),
    onSuccess: () => qc.invalidateQueries({ queryKey: SOURCES_KEY }),
  });
}

// PATCH /knowledge/sources/{id} -- deliberately narrow, matching the
// backend's UpdateSourceRequest: name, classification, a merged config, and
// whether the source's own permissions are followed (audited server-side,
// and refused for a connector that does not carry them). Not connectorType.
export function useUpdateSource() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      sourceId,
      ...body
    }: {
      sourceId: string;
      name?: string;
      classification?: string;
      config?: Record<string, unknown>;
      followSourceAccess?: boolean;
      orgWideWithoutSignIn?: boolean;
      accessScheduleCron?: string;
    }) => api.patch<DataSource>(`/knowledge/sources/${sourceId}`, body),
    onSuccess: () => qc.invalidateQueries({ queryKey: SOURCES_KEY }),
  });
}

// DELETE /knowledge/sources/{id} -- irreversible (§12.5.1): tombstones the
// source and erases every chunk it ever contributed, in every knowledge base
// it was ever synced into, not just one. Invalidates the bases list too
// since a base's sourceIds/doc counts are derived live from KbChunk, not
// stored, so they change the instant this lands.
export function useDeleteSource() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (sourceId: string) =>
      api.delete<{ sourceId: string; documents: number; chunks: number }>(
        `/knowledge/sources/${sourceId}`,
      ),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: SOURCES_KEY });
      qc.invalidateQueries({ queryKey: ["knowledge", "bases"] });
    },
  });
}

export function useSyncSource() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ sourceId, kbId }: { sourceId: string; kbId: string }) =>
      api.post<IngestionJob>(`/knowledge/sources/${sourceId}/sync`, { kbId }),
    onSuccess: () => qc.invalidateQueries({ queryKey: SOURCES_KEY }),
  });
}

// Polls a single ingestion job to terminal. `enabled: !!jobId` lets callers
// pass `null` when nothing is in flight (query stays idle, no request).
export function useIngestionJob(jobId: string | null) {
  const qc = useQueryClient();
  const query = useQuery({
    queryKey: ["knowledge", "jobs", jobId] as const,
    queryFn: () => api.get<IngestionJob>(`/knowledge/jobs/${jobId}`),
    enabled: !!jobId,
    // Pure poll-or-stop decision — no side effects here. Returning `false`
    // once terminal is what actually stops the polling loop.
    refetchInterval: (query) => {
      const status = query.state.data?.status;
      return status && JOB_TERMINAL_STATUSES.has(status) ? false : 1500;
    },
  });
  const status = query.data?.status;
  useEffect(() => {
    if (status && JOB_TERMINAL_STATUSES.has(status)) {
      // Reached succeeded/partial/failed — refresh the sources/bases lists
      // so docCount/lastSync reflect the finished run.
      qc.invalidateQueries({ queryKey: SOURCES_KEY });
    }
  }, [jobId, status, qc]);
  return query;
}

// One sync or access sweep in a source's or base's run log (GET
// /knowledge/sources/{id}/runs, /knowledge/bases/{id}/runs).
export interface SyncRun {
  id: string;
  dataSourceId: string;
  dataSourceName: string;
  // null for an access sweep: it covers every base the source feeds.
  kbId: string | null;
  kbName: string | null;
  kind: "sync" | "access_sweep";
  // null on a run from before the log recorded it (0.74.0).
  trigger: "scheduled" | "manual" | "access_sweep" | null;
  status: string;
  createdAt: string;
  startedAt: string | null;
  finishedAt: string | null;
  durationMs: number | null;
  counts: Record<string, number>;
  // Cut at 1500 characters by the server; `errorOmitted` says how many more.
  error: string | null;
  errorOmitted: number;
}

export interface SyncRunPage {
  items: SyncRun[];
  totalCount: number;
  // When the content schedule (and the access sweep) fires next, in UTC.
  nextRunAt: string | null;
  nextAccessSweepAt: string | null;
}

export type SyncRunScope = { sourceId: string } | { kbId: string };

const RUN_PAGE_SIZE = 20;
// A run still queued this long ago most likely lost its queue entry: the
// scheduler fails it (`knowledge.schedule.STALE_QUEUED`). Polling for it
// would go on for ever.
const RUN_STALE_AFTER_MS = 15 * 60 * 1000;

// Poll while a run that started recently is still queued or running.
export function shouldPollRuns(items: SyncRun[], now: number): boolean {
  return items.some(
    (run) =>
      !JOB_TERMINAL_STATUSES.has(run.status) &&
      now - Date.parse(run.createdAt) < RUN_STALE_AFTER_MS,
  );
}

// The runs newest first, a page of 20 at a time by offset ("Load more" adds
// the next page, as the audit log does). The head of the log -- the total
// and the next scheduled run -- comes from the first page.
export function useSyncRuns(scope: SyncRunScope) {
  const path =
    "sourceId" in scope
      ? `/knowledge/sources/${scope.sourceId}/runs`
      : `/knowledge/bases/${scope.kbId}/runs`;
  const query = useInfiniteQuery({
    queryKey: ["knowledge", "runs", path] as const,
    initialPageParam: 0,
    queryFn: ({ pageParam }) =>
      api.get<SyncRunPage>(`${path}?limit=${RUN_PAGE_SIZE}&offset=${pageParam}`),
    getNextPageParam: (last: SyncRunPage, pages: SyncRunPage[]) => {
      const loaded = pages.reduce((n, p) => n + p.items.length, 0);
      return last.items.length > 0 && loaded < last.totalCount ? loaded : undefined;
    },
    refetchInterval: (q) =>
      shouldPollRuns(q.state.data?.pages.flatMap((p) => p.items) ?? [], Date.now()) ? 5000 : false,
  });
  const pages = query.data?.pages;
  const data: SyncRunPage | undefined = pages?.length
    ? {
        items: pages.flatMap((p) => p.items),
        totalCount: pages[pages.length - 1].totalCount,
        nextRunAt: pages[0].nextRunAt,
        nextAccessSweepAt: pages[0].nextAccessSweepAt,
      }
    : undefined;
  const { fetchNextPage } = query;
  const loadMore = useCallback(async () => {
    await fetchNextPage();
  }, [fetchNextPage]);
  return {
    data,
    isError: query.isError,
    isFetching: query.isFetching,
    hasMore: query.hasNextPage,
    loadMore,
  };
}

export function usePreviewSource() {
  return useMutation({
    mutationFn: (sourceId: string) =>
      api.post<{ items: { uri: string; title: string }[]; sampleText: string }>(
        `/knowledge/sources/${sourceId}/preview`,
        {},
      ),
  });
}

// GET /knowledge/agents/{agentId}/access-hint -- for anyone who may chat with
// the agent: a provider to connect when the caller lacks their own login at a
// source that follows its permissions in a base the agent searches (they see
// only what the whole organisation may until then). Never retried: the hint
// is a nicety, a failure just leaves it out.
export function useAgentAccessHint(agentId: string | null | undefined) {
  return useQuery({
    queryKey: ["knowledge", "agent-access-hint", agentId] as const,
    queryFn: () =>
      api.get<{ sourceAccessHint: SourceAccessHint | null }>(
        `/knowledge/agents/${encodeURIComponent(agentId ?? "")}/access-hint`,
      ),
    enabled: !!agentId,
    retry: false,
    staleTime: 5 * 60_000,
  });
}
