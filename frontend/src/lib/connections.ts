// Connections (personal and organisation accounts at other services): types
// and hooks over /connections/*, /oauth/* and /agents/{id}/tool-access.
// Server data only -- no component state lives here, so a background
// refetch can never close a dialog or drop a banner.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError, api } from "@/lib/api";

export type IntegrationKind = "oauth" | "credential";
export type OAuthProviderId = "microsoft" | "google";
export type Owner = "me" | "organisation";

/** What a login field's choices are and how a form starts with them. Passed
 *  through from the capa's manifest, so snake_case; the `*_translations` are
 *  absent without a catalog. */
export interface LoginFieldChoices {
  /** The fixed choices of a `select` field, in order. */
  options?: string[];
  /** The text shown for an option instead of its raw value. */
  option_labels?: Record<string, string>;
  /** Per option: locale -> text. */
  option_labels_translations?: Record<string, Record<string, string>>;
  /** `access_list` only: the levels an entry can have, and the entries. */
  levels?: { key: string; label: string; label_translations?: Record<string, string> }[];
  entries?: {
    key: string;
    label: string;
    help?: string;
    label_translations?: Record<string, string>;
    help_translations?: Record<string, string>;
  }[];
  /** What the form of a NEW login starts with; never applied to an edit. */
  preselect?: string;
  /** False: a change does not say another account, so the stored password
   *  need not be typed again. */
  names_account?: boolean;
}

export interface CredentialField extends LoginFieldChoices {
  key: string;
  label: string;
  kind: string;
  required?: boolean;
  default?: string;
  placeholder?: string;
  help?: string;
  /** Shown only while the select field `field` holds one of `any_of`. */
  shown_when?: { field: string; any_of: string[] } | null;
  label_translations?: Record<string, string>;
  help_translations?: Record<string, string>;
  placeholder_translations?: Record<string, string>;
}

export interface Integration {
  name: string;
  label: string;
  summary: string;
  toolKey: string;
  kind: IntegrationKind;
  provider: OAuthProviderId | null;
  credentialType: string | null;
  credentialFields: CredentialField[];
  available: boolean;
  capaId: string;
  /** The plugin's requested permissions, for "make available" (Task 22). */
  permissions?: string[];
  /** Opt-in permissions a person may switch on when signing in. */
  scopeOptions?: ScopeOption[];
  /** The administrators allow nobody's own login to it. */
  blocked?: boolean;
  /** `blocked`: the entries of the administrators' list that do it, where they have another name. */
  blockedAs?: string[];
}

/** Extra permissions a capa offers for its provider's sign-in, off unless
 *  switched on (e.g. Microsoft 365's "Teams as me"). */
export interface ScopeOption {
  key: string;
  label: string;
  help: string;
  scopes: string[];
  label_translations?: Record<string, string>;
  help_translations?: Record<string, string>;
}

/** The option that lets oc8 read with whom a person chats in Teams (`ScopeOption.key`). */
export const TEAMS_CHATS = "teams_chats";

export interface Connection {
  id: string;
  kind: IntegrationKind;
  integration: string | null;
  provider: string | null;
  credentialType: string | null;
  accountLabel: string;
  owner: "me" | "organisation" | "member";
  ownerMemberId: string | null;
  ownerName: string | null;
  /** OAuth: active | needs_reauth | revoked. Credential: ok | failed | untested. */
  status: string;
  grantType: string | null;
  createdAt: string;
  createdByName: string | null;
  lastTestedAt: string | null;
  lastTestOk: boolean | null;
  /** A credential only: the departments it is enabled for, or all of them. */
  departmentIds?: string[];
  allDepartments?: boolean;
  /** A credential only: required field keys without a value. */
  incomplete?: string[];
  usedBy?: CredentialUsedBy;
  /** A sign-in only: the permissions it was granted. */
  scopes?: string[];
}

/** What uses a login: departments it is enabled for (or wired to) and
 *  agents that chose it. */
export interface CredentialUsedBy {
  departments: string[];
  agents: string[];
  /** Names of the data sources that read it: a delete never overrides them. */
  dataSources?: string[];
}

export interface CredentialCheck {
  ok: boolean;
  reason: "auth" | "unreachable" | "address_refused" | "nothing_allowed" | "invalid" | null;
  detail: string | null;
  //: When ok and the login's check said who it is (a bot's name).
  label?: string | null;
}

export interface ConnectionRequiredInfo {
  integration: string;
  provider: string | null;
  label: string;
  reason:
    | "not_connected"
    | "needs_reauth"
    | "no_acting_person"
    | "schedule_without_owner"
    | "schedule_needs_confirmation"
    | "trigger_without_person"
    | "binding_needs_confirmation"
    | "personal_account_withheld"
    | "own_login_needed"
    | "not_configured"
    | "ambiguous"
    | "incomplete"
    | "blocked"
    | "update_required"
    | "login_unusable";
  /** `incomplete`: the required field keys the login leaves empty. */
  missing?: string[];
  /** `blocked`: as `Integration.blockedAs`. */
  blockedAs?: string[];
}

/** A tool a run's listing skipped for an admin's configuration error
 *  (`RunDTO.toolNotices`). Non-blocking, unlike `ConnectionRequiredInfo`. */
export interface ToolNoticeInfo {
  tool: string;
  integration: string;
  label: string;
  reason: "incomplete" | "ambiguous" | "update_required" | "login_unusable";
  missing: string[];
}

/** The login an agent's tool uses in the viewer's own chat, and where it
 *  comes from -- or why there is none (`GET …/tool-access/{key}/effective`). */
export interface EffectiveLogin {
  credentialId: string | null;
  credentialName: string | null;
  source: "agent" | "own" | "department" | "organisation" | "legacy" | null;
  /** Why no login is used: the resolver's reasons, or any other refusal
   *  the runtime gives (e.g. `binding_needs_confirmation`). */
  reason:
    | "not_configured"
    | "ambiguous"
    | "incomplete"
    | "not_connected"
    | ConnectionRequiredInfo["reason"]
    | null;
  missing: string[];
}

export interface AgentToolAccess {
  toolKey: string;
  integration: string;
  label: string;
  kind: IntegrationKind;
  mode: "default" | "user" | "fixed";
  defaultMode: "user" | "organisation";
  oauthConnectionId: string | null;
  credentialId: string | null;
  targetLabel: string | null;
  targetOwnerName: string | null;
  targetMissing: boolean;
  /** A fixed binding runs refuse (`binding_needs_confirmation`) until its
   *  owner or an administrator saves it again. */
  needsConfirmation: boolean;
  confirmationReason: "not_confirmed" | "agent_changed" | null;
  /** Saving it again would not confirm it: the department's owner confirms on their card. */
  ownerConfirms?: boolean;
}

export interface AccessOption {
  kind: "user" | "oauth" | "credential";
  id: string | null;
  label: string;
  owner: "organisation" | "me" | "member" | null;
  ownerName: string | null;
}

/** Codes of `POST /oauth/{provider}/complete`'s typed failures, plus the
 *  provider-returned ones the callback redirect carries in `?error=`. */
export const OAUTH_ERROR_CODES = [
  "admin_consent_required",
  "tenant_mismatch",
  "account_unresolved",
  "not_permitted",
  "account_conflict",
  "exchange_failed",
  "consent_required",
  "access_denied",
  "interaction_required",
  "provider_error",
] as const;
export type OAuthErrorCode = (typeof OAUTH_ERROR_CODES)[number];

function isOAuthErrorCode(v: unknown): v is OAuthErrorCode {
  return typeof v === "string" && (OAUTH_ERROR_CODES as readonly string[]).includes(v);
}

export class OAuthCompleteError extends Error {
  code: OAuthErrorCode;
  /** Microsoft only: where an administrator grants consent. */
  adminConsentUrl: string | null;
  constructor(code: OAuthErrorCode, adminConsentUrl: string | null = null) {
    super(code);
    this.name = "OAuthCompleteError";
    this.code = code;
    this.adminConsentUrl = adminConsentUrl;
  }
}

export const connectionKeys = {
  all: ["connections"] as const,
  integrations: ["connections", "integrations"] as const,
  mine: ["connections", "mine"] as const,
  organisation: ["connections", "organisation"] as const,
  members: ["connections", "members"] as const,
};

export type ConnectionState = "unavailable" | "not_connected" | "connected" | "needs_reauth";

/** The caller's own state for one integration. Organisation and other
 *  members' rows never count: a person is "connected" only with their own. */
export function connectionStateOf(
  integration: Integration | undefined,
  mine: readonly Connection[],
): { state: ConnectionState; connections: Connection[] } {
  if (!integration || !integration.available) return { state: "unavailable", connections: [] };
  const own = mine.filter((c) => c.integration === integration.name && c.owner === "me");
  if (own.length === 0) return { state: "not_connected", connections: [] };
  const healthy = own.some((c) =>
    c.kind === "oauth" ? c.status === "active" : c.status !== "failed",
  );
  return { state: healthy ? "connected" : "needs_reauth", connections: own };
}

export function useIntegrations() {
  return useQuery({
    queryKey: connectionKeys.integrations,
    queryFn: () => api.get<Integration[]>("/connections/integrations"),
  });
}

export function useMyConnections(enabled = true) {
  return useQuery({
    queryKey: connectionKeys.mine,
    queryFn: () => api.get<Connection[]>("/connections/mine"),
    enabled,
  });
}

export function useOrganisationConnections(enabled: boolean) {
  return useQuery({
    queryKey: connectionKeys.organisation,
    queryFn: () => api.get<Connection[]>("/connections/organisation"),
    enabled,
  });
}

export function useMemberConnections(enabled: boolean) {
  return useQuery({
    queryKey: connectionKeys.members,
    queryFn: () => api.get<Connection[]>("/connections/members"),
    enabled,
  });
}

/** Connections changed: refresh them and every agent's tool-access data
 *  (bindings, their labels and the pickable options depend on them). */
function useInvalidateConnections() {
  const qc = useQueryClient();
  return () =>
    Promise.all([
      qc.invalidateQueries({ queryKey: connectionKeys.all }),
      qc.invalidateQueries({
        queryKey: ["agents"],
        predicate: (q) => q.queryKey[2] === "tool-access",
      }),
    ]);
}

export function useStartOAuth() {
  return useMutation({
    mutationFn: ({
      provider,
      owner,
      scopeOptions = [],
    }: {
      provider: OAuthProviderId;
      owner: Owner;
      scopeOptions?: string[];
    }) =>
      api.post<{ authorizationUrl: string }>(`/oauth/${provider}/start`, {
        scopeSet: "tools",
        owner,
        ...(scopeOptions.length ? { scopeOptions } : {}),
      }),
  });
}

/** Finishes the OAuth round trip with the `pending` id the callback redirect
 *  carried. A typed failure rejects with an `OAuthCompleteError`. */
export function useCompleteOAuth() {
  const invalidate = useInvalidateConnections();
  return useMutation({
    mutationFn: async ({ provider, pending }: { provider: OAuthProviderId; pending: string }) => {
      try {
        const out = await api.post<{ connected: string; connection: Connection }>(
          `/oauth/${provider}/complete`,
          {
            pending,
          },
        );
        return out.connection;
      } catch (err) {
        const body = (err instanceof ApiError ? err.body : undefined) as
          | { error?: unknown; adminConsentUrl?: unknown }
          | undefined;
        if (isOAuthErrorCode(body?.error)) {
          throw new OAuthCompleteError(
            body.error,
            typeof body.adminConsentUrl === "string" ? body.adminConsentUrl : null,
          );
        }
        throw err;
      }
    },
    onSuccess: invalidate,
  });
}

/** Removes a connection. A login still in use answers 409 unless `force`
 *  (then agents that chose it are left without one, never switched). */
export function useDisconnect() {
  const invalidate = useInvalidateConnections();
  return useMutation({
    mutationFn: (c: Pick<Connection, "id" | "kind"> & { force?: boolean }) =>
      api.delete(
        c.kind === "oauth"
          ? `/connections/oauth/${c.id}`
          : `/connections/credentials/${c.id}${c.force ? "?force=true" : ""}`,
      ),
    onSuccess: invalidate,
  });
}

/** Enables an organisation login for departments (or all of them). */
export function useSetCredentialDepartments() {
  const invalidate = useInvalidateConnections();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      id,
      departmentIds,
      allDepartments,
    }: {
      id: string;
      departmentIds: string[];
      allDepartments: boolean;
    }) =>
      api.put<Connection>(`/connections/credentials/${id}/departments`, {
        departmentIds,
        allDepartments,
      }),
    onSuccess: () =>
      Promise.all([invalidate(), qc.invalidateQueries({ queryKey: ["credentials"] })]),
  });
}

/** Whether `err` is the 409 a login still in use answers on delete. */
export function isCredentialInUse(err: unknown): boolean {
  return err instanceof ApiError && err.status === 409;
}

/** The missing field keys of a 422 `credential_incomplete`, else null. */
export function incompleteFields(err: unknown): string[] | null {
  if (!(err instanceof ApiError) || err.status !== 422) return null;
  const detail = (err.body as { detail?: unknown } | undefined)?.detail as
    | { code?: unknown; missing?: unknown }
    | undefined;
  if (detail?.code !== "credential_incomplete" || !Array.isArray(detail.missing)) return null;
  return detail.missing.filter((k): k is string => typeof k === "string");
}

/** The field a 422 names as holding a choice that is not allowed: an
 *  `access_list` (`credential_access_list`) or a select
 *  (`credential_select_option`); else null. */
export function refusedChoice(err: unknown): { kind: "list" | "option"; field: string } | null {
  if (!(err instanceof ApiError) || err.status !== 422) return null;
  const detail = (err.body as { detail?: { code?: unknown; field?: unknown } } | undefined)?.detail;
  if (typeof detail?.field !== "string") return null;
  if (detail.code === "credential_access_list") return { kind: "list", field: detail.field };
  if (detail.code === "credential_select_option") return { kind: "option", field: detail.field };
  return null;
}

/** A binding refused with 422 `login_for_another_agent`: the login was
 *  connected for another agent alone ("only this agent"). */
export function loginForAnotherAgent(err: unknown): boolean {
  if (!(err instanceof ApiError) || err.status !== 422) return false;
  const detail = (err.body as { detail?: { code?: unknown } } | undefined)?.detail;
  return detail?.code === "login_for_another_agent";
}

/** A check of an edited login refused a 422 `credential_secret_required`:
 *  its values changed where the stored secret would go, so the secret must
 *  be typed again. */
export function secretRequired(err: unknown): boolean {
  if (!(err instanceof ApiError) || err.status !== 422) return false;
  const detail = (err.body as { detail?: { code?: unknown } } | undefined)?.detail;
  return detail?.code === "credential_secret_required";
}

export function useCheckCredential() {
  return useMutation({
    mutationFn: (body: {
      integration: string;
      fieldValues: Record<string, string>;
      /** The stored login being edited: a blank secret is checked with the stored one. */
      credentialId?: string;
    }) => api.post<CredentialCheck>("/connections/credentials/check", body),
  });
}

export function useCreateCredentialConnection() {
  const invalidate = useInvalidateConnections();
  return useMutation({
    mutationFn: (body: {
      integration: string;
      owner: Owner;
      fieldValues: Record<string, string>;
      /** How the login is listed; the backend takes the app's name when absent. */
      name?: string;
    }) => api.post<Connection>("/connections/credentials", body),
    onSuccess: invalidate,
  });
}

/** An organisation access's values ("Bearbeiten"): the existing admin route. */
export function useUpdateOrganisationCredential() {
  const invalidate = useInvalidateConnections();
  return useMutation({
    mutationFn: ({ id, fieldValues }: { id: string; fieldValues: Record<string, string> }) =>
      api.patch(`/credentials/${id}`, { fieldValues }),
    onSuccess: invalidate,
  });
}

/** A person's own login ("Bearbeiten"): owner-only; an empty secret is kept. */
export function useUpdateMyCredential() {
  const invalidate = useInvalidateConnections();
  return useMutation({
    mutationFn: ({ id, fieldValues }: { id: string; fieldValues: Record<string, string> }) =>
      api.patch<Connection>(`/connections/credentials/${id}`, { fieldValues }),
    onSuccess: invalidate,
  });
}

/**
 * The non-secret values stored on a login, to prefill its edit form. A
 * personal login has an owner-only read; an organisation login is read from
 * the organisation list (the right that editing it needs anyway).
 */
export function useStoredLoginValues(
  id: string | undefined,
  owner: Owner,
  credentialType: string | null,
) {
  return useQuery({
    queryKey: ["connections", "stored-values", owner, id],
    enabled: !!id,
    // The form owns the values once it shows them: never refetch under it.
    staleTime: Number.POSITIVE_INFINITY,
    gcTime: 0,
    queryFn: async (): Promise<Record<string, string>> => {
      let stored: { fieldValues?: Record<string, unknown> } | undefined;
      if (owner === "me") {
        stored = await api.get<{ fieldValues?: Record<string, unknown> }>(
          `/connections/credentials/${id}`,
        );
      } else {
        const rows = await api.get<{ id: string; fieldValues?: Record<string, unknown> }[]>(
          credentialType
            ? `/credentials?type=${encodeURIComponent(credentialType)}`
            : "/credentials",
        );
        stored = rows.find((r) => r.id === id);
      }
      return Object.fromEntries(
        Object.entries(stored?.fieldValues ?? {}).map(([k, v]) => [k, v == null ? "" : String(v)]),
      );
    },
  });
}

export function useTestConnection() {
  const invalidate = useInvalidateConnections();
  return useMutation({
    mutationFn: (id: string) => api.post<CredentialCheck>(`/connections/credentials/${id}/test`),
    onSuccess: invalidate,
  });
}

export function useAdminConsentUrl(enabled: boolean) {
  return useQuery({
    queryKey: ["oauth", "microsoft", "admin-consent-url"],
    queryFn: () => api.get<{ url: string }>("/oauth/microsoft/admin-consent-url"),
    enabled,
    retry: false,
    staleTime: Number.POSITIVE_INFINITY,
  });
}

export function useConnectionState(name: string) {
  const integrations = useIntegrations();
  const mine = useMyConnections();
  const integration = integrations.data?.find((i) => i.name === name);
  return {
    isLoading: integrations.isLoading || mine.isLoading,
    integration,
    ...connectionStateOf(integration, mine.data ?? []),
  };
}

const accessKey = (agentId: string) => ["agents", agentId, "tool-access"] as const;

export function useAgentToolAccess(agentId: string) {
  return useQuery({
    queryKey: accessKey(agentId),
    queryFn: () => api.get<AgentToolAccess[]>(`/agents/${agentId}/tool-access`),
    enabled: !!agentId,
  });
}

export function useAgentToolAccessOptions(agentId: string, toolKey: string, enabled: boolean) {
  return useQuery({
    queryKey: [...accessKey(agentId), toolKey, "options"],
    queryFn: () => api.get<AccessOption[]>(`/agents/${agentId}/tool-access/${toolKey}/options`),
    enabled: enabled && !!agentId,
  });
}

export function useEffectiveLogin(agentId: string, toolKey: string) {
  return useQuery({
    queryKey: [...accessKey(agentId), toolKey, "effective"],
    queryFn: () => api.get<EffectiveLogin>(`/agents/${agentId}/tool-access/${toolKey}/effective`),
    enabled: !!agentId,
  });
}

export function useSetAgentToolAccess(agentId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      toolKey,
      body,
    }: {
      toolKey: string;
      body: {
        mode: "user" | "fixed";
        oauthConnectionId?: string;
        credentialId?: string;
        confirmShare?: boolean;
      };
    }) => api.put<AgentToolAccess>(`/agents/${agentId}/tool-access/${toolKey}`, body),
    onSuccess: () => qc.invalidateQueries({ queryKey: accessKey(agentId) }),
  });
}

export function useResetAgentToolAccess(agentId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (toolKey: string) => api.delete(`/agents/${agentId}/tool-access/${toolKey}`),
    onSuccess: () => qc.invalidateQueries({ queryKey: accessKey(agentId) }),
  });
}

/** A tool call the department frame (or the agent's own guardrails)
 *  withholds (backend oc8.connections.tool_denied): which tool, and whose
 *  guardrails allow it. */
export interface ToolDeniedInfo {
  connection: string;
  tool: string | null;
  label: string | null;
  right: string | null;
  reason:
    | "tool_not_in_frame"
    | "connection_not_in_frame"
    | "connection_disabled"
    | "right_not_granted";
  scope: "department" | "agent";
  departmentId: string | null;
  agentId: string | null;
}
