// Agents as templates: the template catalog (capa templates and agents one
// may start a new agent from) and the hire of a copy of an agent.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { fill } from "@/components/connections/texts";
import { ApiError, api } from "@/lib/api";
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
  dropped: { knowledge: number; skills: number };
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
  dropped: { knowledge: number; skills: number };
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

function isNotFound(err: unknown): boolean {
  return err instanceof ApiError && err.status === 404;
}

/** "2 knowledge sources, 1 skills not carried over — no access", a zero
 *  part left out; "" when nothing is left out. */
export function droppedNote(
  dropped: { knowledge: number; skills: number },
  t: (en: string, de?: string) => string,
): string {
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
