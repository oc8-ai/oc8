// The "System verbinden" window's server data: the catalogue of systems
// (`GET /systems`), a test of unsaved values (`POST /systems/check`) and the
// one call that connects a system, its login and its agent
// (`POST /systems/connect`). Server data only -- the window's form state
// lives in the component.
import {
  type UseMutationResult,
  type UseQueryResult,
  useMutation,
  useQueries,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { ApiError, api, fetchSystemIcon } from "@/lib/api";
import {
  type Connection,
  type CredentialCheck,
  type CredentialField,
  type IntegrationKind,
  connectionKeys,
} from "@/lib/connections";

/** Who may use the login: one agent, one department, the whole organisation. */
export type SystemScope = "agent" | "department" | "org";

/** Why a scope is not offered to this caller. */
export type ScopeRefusal =
  | "not_allowed"
  | "department_has_login"
  | "org_has_login"
  | "personal_department"
  | "no_department";

/** The scopes in the order the window offers them. */
export const SYSTEM_SCOPES: readonly SystemScope[] = ["agent", "department", "org"];

export interface SystemEntry {
  name: string;
  label: string;
  summary: string;
  summaryTranslations: Record<string, string>;
  category: string | null;
  kind: IntegrationKind;
  toolKey: string;
  credentialType: string | null;
  credentialFields: CredentialField[];
  installed: boolean;
  enabled: boolean;
  capaId: string | null;
  /** "window": this window connects it; "oauth": a person signs in;
   *  "admin": an administrator must make it available first. */
  connectVia: "window" | "oauth" | "admin";
  /** Per scope: null when this caller may connect it there, else why not. */
  scopes: Record<SystemScope, ScopeRefusal | null>;
  /** The login the asked-for context already uses, and at which scope. */
  connectedScope: SystemScope | null;
  connectedCredentialId: string | null;
  /** Its records can be shown in the company overview. */
  world?: boolean;
}

/** Whose view the catalogue is for: an agent (its department), a
 *  department, or neither (the Connections page). */
export interface SystemContext {
  agentId?: string;
  departmentId?: string;
}

/** One system to connect: tested values and who may use the login. The
 *  shape `POST /systems/connect` and a hire's `connect` list both take. */
export interface SystemConnectItem {
  capa: string;
  fieldValues: Record<string, string>;
  scope: SystemScope;
  name?: string;
}

/** A system checked in the window during a hire, connected by the hire call. */
export interface PendingSystemConnect extends SystemConnectItem {
  label: string;
  toolKey: string;
}

export interface SystemConnectResult {
  toolKey: string;
  connectionId: string | null;
  credential: Connection;
  check: CredentialCheck;
  installedNow: boolean;
  scope: SystemScope;
}

export const systemKeys = {
  all: ["systems"] as const,
  list: (ctx: SystemContext) =>
    ["systems", "list", ctx.agentId ?? null, ctx.departmentId ?? null] as const,
};

function contextQuery(ctx: SystemContext): string {
  const params = new URLSearchParams();
  if (ctx.agentId) params.set("agentId", ctx.agentId);
  if (ctx.departmentId) params.set("departmentId", ctx.departmentId);
  const qs = params.toString();
  return qs ? `?${qs}` : "";
}

export function useSystems(ctx: SystemContext, enabled = true): UseQueryResult<SystemEntry[]> {
  return useQuery({
    queryKey: systemKeys.list(ctx),
    queryFn: () => api.get<SystemEntry[]>(`/systems${contextQuery(ctx)}`),
    enabled,
  });
}

/** The catalogue as each of `departmentIds` sees it: which department may
 *  get a login where (its `department` scope's refusal is per department). */
export function useSystemsByDepartment(
  departmentIds: readonly string[],
  enabled = true,
): { data: Record<string, SystemEntry[]>; isLoading: boolean } {
  return useQueries({
    queries: departmentIds.map((departmentId) => ({
      queryKey: systemKeys.list({ departmentId }),
      queryFn: () => api.get<SystemEntry[]>(`/systems${contextQuery({ departmentId })}`),
      enabled,
    })),
    combine: (results) => ({
      data: Object.fromEntries(
        departmentIds.flatMap((id, i) => {
          const data = results[i]?.data;
          return Array.isArray(data) ? [[id, data] as const] : [];
        }),
      ),
      isLoading: results.some((r) => r.isLoading),
    }),
  });
}

/** A system's icon as an object URL, null without one (mirrors `useCapaIcon`). */
export function useSystemIcon(name: string | null): UseQueryResult<string | null> {
  return useQuery({
    queryKey: ["systems", "icon", name],
    queryFn: async () => {
      const blob = await fetchSystemIcon(name!);
      return blob ? URL.createObjectURL(blob) : null;
    },
    enabled: !!name,
    staleTime: Infinity,
  });
}

/** Test a system's unsaved values; stores and installs nothing. */
export function useCheckSystem(): UseMutationResult<
  CredentialCheck,
  Error,
  { capa: string; fieldValues: Record<string, string> }
> {
  return useMutation({
    mutationFn: (body: { capa: string; fieldValues: Record<string, string> }) =>
      api.post<CredentialCheck>("/systems/check", body),
    // The values hold a secret: never keep them in the cache.
    gcTime: 0,
  });
}

export function useConnectSystem(): UseMutationResult<
  SystemConnectResult,
  Error,
  SystemConnectItem & SystemContext
> {
  const qc = useQueryClient();
  return useMutation({
    // The values hold a secret: never keep them in the cache.
    gcTime: 0,
    mutationFn: ({ agentId, departmentId, ...item }: SystemConnectItem & SystemContext) =>
      api.post<SystemConnectResult>("/systems/connect", {
        ...item,
        ...(agentId ? { agentId } : {}),
        ...(departmentId ? { departmentId } : {}),
      }),
    onSuccess: (_result, vars) =>
      Promise.all([
        qc.invalidateQueries({ queryKey: systemKeys.all }),
        qc.invalidateQueries({ queryKey: connectionKeys.all }),
        qc.invalidateQueries({ queryKey: ["mcp", "connections"] }),
        // A connect may install a system: the capas list shows it.
        qc.invalidateQueries({ queryKey: ["plugins", "available"] }),
        vars.agentId
          ? qc.invalidateQueries({ queryKey: ["agents", vars.agentId, "tool-access"] })
          : Promise.resolve(),
      ]),
  });
}

/** The server's own test of a connect failed (422 `connection_test_failed`):
 *  its check, else null. */
export function connectTestFailure(err: unknown): CredentialCheck | null {
  if (!(err instanceof ApiError) || err.status !== 422) return null;
  const detail = (err.body as { detail?: unknown } | undefined)?.detail as
    | { code?: unknown; check?: unknown }
    | undefined;
  if (detail?.code !== "connection_test_failed") return null;
  const check = detail.check as CredentialCheck | undefined;
  return check && typeof check === "object"
    ? check
    : { ok: false, reason: "invalid", detail: null, label: null };
}

/** `preferred` when this caller may use it, else the first allowed scope in
 *  the window's order, else null (nothing may be chosen). */
export function firstAllowedScope(entry: SystemEntry, preferred: SystemScope): SystemScope | null {
  if (entry.scopes[preferred] === null) return preferred;
  return SYSTEM_SCOPES.find((scope) => entry.scopes[scope] === null) ?? null;
}

/** The entry as this window may offer it: a connect outside a hire needs an
 *  agent for "only this agent" (else 422 `agent_required`), so without one
 *  that scope is not offered. A hire supplies its agent itself. */
export function offeredEntry(entry: SystemEntry, ctx: SystemContext, pending = false): SystemEntry {
  if (pending || ctx.agentId || entry.scopes.agent !== null) return entry;
  return { ...entry, scopes: { ...entry.scopes, agent: "no_department" } };
}
