// Agents as templates: the template catalog (capa templates and agents one
// may start a new agent from) and the hire of a copy of an agent.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { fill } from "@/components/connections/texts";
import { ApiError, api } from "@/lib/api";
import { withConfirmedNames } from "@/lib/confirmed-names";
import { errorCode } from "@/lib/hire-error";
import type {
  HireConnectionBody,
  HireOverridesBody,
  HireTriggerSettingsBody,
  TemplateConnectionDTO,
  TemplateTriggerPreview,
  TriggerOffDTO,
} from "@/lib/hooks";

export type CatalogKind = "capa_installed" | "capa_available" | "agent" | "agent_shared";
export type CatalogView = "capas" | "agents" | "all";

/** One thing a new agent can start from (`GET /agent-templates/catalog`). */
export interface CatalogItemDTO {
  kind: CatalogKind;
  /** The capa id, the plugin id (not installed) or the agent id. */
  id: string;
  label: string;
  roleTitle: string;
  summary: string;
  avatarSeed: string;
  /** For an agent: the kind of the department it is in -- not where a copy
   *  goes (that follows the person hiring). */
  scope: "department" | "personal";
  departmentName: string | null;
  sharedBy: string | null;
  systems: string[];
  hasTriggers: boolean;
  knowledgeDropped: number;
  skillsDropped: number;
  requiresInstall: boolean;
  canInstall: boolean;
  triggerToken: string | null;
}

export type TemplateCandidate = CatalogItemDTO & { score?: number };

/** The part's candidates as the card can use them: catalog items with a kind
 *  and an id, at most three. Anything else is left out. */
export function templateCandidates(raw: unknown): TemplateCandidate[] {
  if (!Array.isArray(raw)) return [];
  return raw
    .filter(
      (c): c is TemplateCandidate =>
        !!c &&
        typeof c === "object" &&
        typeof (c as TemplateCandidate).kind === "string" &&
        typeof (c as TemplateCandidate).id === "string" &&
        typeof (c as TemplateCandidate).label === "string",
    )
    .slice(0, 3);
}

const catalogKey = ["agent-templates", "catalog"] as const;

export function useTemplateCatalog(view: CatalogView, enabled = true, q?: string) {
  return useQuery({
    queryKey: [...catalogKey, view, q ?? ""],
    queryFn: () => {
      const params = new URLSearchParams({ view });
      if (q?.trim()) params.set("q", q.trim());
      return api.get<CatalogItemDTO[]>(`/agent-templates/catalog?${params.toString()}`);
    },
    enabled,
  });
}

/** What a copy of an agent leaves out. `rules` comes with the preview and
 *  the hire only (it depends on the target department). */
export interface CopyDropped {
  knowledge: number;
  skills: number;
  rules?: number;
}

/** What a copy of an agent fills the hire wizard with, for one target
 *  department (`GET /agents/{id}/hire-copy/preview`). */
export interface AgentCopyPreviewDTO {
  name: string;
  roleTitle: string;
  /** The published mission, in full. */
  mission: string;
  /** In the order `triggerSettings[].trigger` names them. */
  triggers: TemplateTriggerPreview[];
  triggerToken: string | null;
  /** Every login is optional; availability is for the department asked. */
  connectionsOptional: TemplateConnectionDTO[];
  /** What the copy leaves out: knowledge and skills the hirer may not use,
   *  and the source's rules that do not fit the department asked. */
  dropped: CopyDropped;
  /** The model the copy runs on unless the hire picks another; null is the
   *  organisation's default. */
  modelConfigId: string | null;
  modelName: string | null;
}

const previewKey = (sourceId: string, departmentId: string) =>
  ["agent-templates", "copy-preview", sourceId, departmentId] as const;

export function useAgentCopyPreview(sourceId: string | null, departmentId: string) {
  return useQuery({
    queryKey: previewKey(sourceId ?? "", departmentId),
    queryFn: () =>
      api.get<AgentCopyPreviewDTO>(
        `/agents/${encodeURIComponent(sourceId ?? "")}/hire-copy/preview?departmentId=${encodeURIComponent(departmentId)}`,
      ),
    enabled: !!sourceId && !!departmentId,
    retry: false,
  });
}

export interface HireCopyBody extends HireOverridesBody {
  sourceId: string;
  departmentId: string;
  optionalConnections?: HireConnectionBody[];
  /** Binding one's own login in a personal department shares it. */
  confirmShare?: boolean;
  triggerSettings?: HireTriggerSettingsBody[];
  /** The preview's: required whenever the source has triggers. */
  triggerToken?: string;
}

export interface HireCopyResult {
  agentId: string;
  triggersOff?: TriggerOffDTO[];
  dropped: CopyDropped;
}

/** Hire a copy of an agent (`POST /agents/{id}/hire-copy`). */
export function useHireCopy() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ sourceId, ...body }: HireCopyBody) =>
      api.post<HireCopyResult>(`/agents/${encodeURIComponent(sourceId)}/hire-copy`, body),
    // The source changed or is gone: what the wizard showed is stale.
    onError: (err) => {
      const code = errorCode(err);
      if (code === "source_changed" || code === "source_not_copyable" || isNotFound(err))
        void qc.invalidateQueries({ queryKey: ["agent-templates"] });
    },
    onSuccess: () => qc.invalidateQueries({ queryKey: ["agents"] }),
  });
}

/** Install a capa agent template found on disk, for the Copilot's suggestion
 *  card (`POST /capas/install-from-disk`, `plugin:manage`). A fresh install is
 *  enabled in the same step with what its manifest asks for -- the explicit
 *  `/capas/{id}/enable` would need those permissions named. Resolves to the
 *  installed capa's id: the template is then a `capa_installed` one. */
export function useInstallTemplateCapa() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (pluginId: string) => {
      const version = await withConfirmedNames((confirmed) =>
        api.post<{ pluginId: string }>("/capas/install-from-disk", {
          pluginId,
          enable: true,
          ...confirmed,
        }),
      );
      return { capaId: version.pluginId };
    },
    onSuccess: async () => {
      // The dialog lists the installed templates afresh.
      await Promise.all([
        qc.invalidateQueries({ queryKey: ["capas", "agent-templates"] }),
        qc.invalidateQueries({ queryKey: ["agent-templates"] }),
        qc.invalidateQueries({ queryKey: ["plugins"] }),
        qc.invalidateQueries({ queryKey: ["connections"] }),
      ]);
    },
  });
}

function isNotFound(err: unknown): boolean {
  return err instanceof ApiError && err.status === 404;
}

/** "2 knowledge sources, 1 skills not carried over — no access", a zero
 *  part left out, then -- as a sentence of its own -- the source's rules
 *  that do not fit; "" when nothing is left out. */
export function droppedNote(dropped: CopyDropped, t: (en: string, de?: string) => string): string {
  const notes = [accessNote(dropped, t), rulesNote(dropped.rules ?? 0, t)];
  return notes.filter(Boolean).join(" · ");
}

function rulesNote(rules: number, t: (en: string, de?: string) => string): string {
  if (rules <= 0) return "";
  return fill(
    t(
      "{rules} rules not carried over — they do not fit this department.",
      "{rules} Regeln nicht übernommen — sie passen nicht zu dieser Abteilung.",
    ),
    { rules: String(rules) },
  );
}

function accessNote(dropped: CopyDropped, t: (en: string, de?: string) => string): string {
  const values = { knowledge: String(dropped.knowledge), skills: String(dropped.skills) };
  if (dropped.knowledge > 0 && dropped.skills > 0)
    return fill(
      t(
        "{knowledge} knowledge sources, {skills} skills not carried over — no access",
        "{knowledge} Wissensquellen, {skills} Skills nicht übernommen — kein Zugriff",
      ),
      values,
    );
  if (dropped.knowledge > 0)
    return fill(
      t(
        "{knowledge} knowledge sources not carried over — no access",
        "{knowledge} Wissensquellen nicht übernommen — kein Zugriff",
      ),
      values,
    );
  if (dropped.skills > 0)
    return fill(
      t(
        "{skills} skills not carried over — no access",
        "{skills} Skills nicht übernommen — kein Zugriff",
      ),
      values,
    );
  return "";
}
