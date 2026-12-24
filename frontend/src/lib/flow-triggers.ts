// A flow's triggers (`/flows/{id}/triggers`, `/flow-triggers/{id}`): what
// starts the flow besides a person: a schedule, a secret webhook URL, a
// capa's event heard through one of the flow's agents, or another agent run
// or flow finishing. The editor's "Starts" section reads and writes them.

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api } from "@/lib/api";
import type { TriggerEventDTO, TriggerPollStatus, TriggerSettingValue } from "@/lib/hooks";

type Tr = (en: string, de: string) => string;

/** Start data a fire sets: a start field from a path into the event
 *  (`$.event.from`), or a fixed value. */
export interface StartDataMapping {
  map: Record<string, string>;
  fixed: Record<string, unknown>;
}

export type FlowTriggerKind = "cron" | "webhook" | "event";

/** What the "Add trigger" picker offers: the event kinds split by what
 *  they listen on. */
export type FlowTriggerChoice = "cron" | "webhook" | "capa" | "agent_run" | "flow_run";

export const CORE_SOURCE = "core";
export const AGENT_RUN_FINISHED = "agent_run.finished";
export const FLOW_RUN_FINISHED = "flow_run.finished";

export interface FlowTriggerDTO {
  id: string;
  flowId: string;
  kind: FlowTriggerKind;
  name: string | null;
  enabled: boolean;
  /** `paused`: switched off by the system, `lastSkipReason` says why. */
  status: "active" | "paused" | "off";
  cronExpression: string | null;
  timezone: string | null;
  nextRunAt: string | null;
  lastRunAt: string | null;
  lastSkipReason: string | null;
  eventSource: string | null;
  eventType: string | null;
  listeningAgentId: string | null;
  listeningAgentName: string | null;
  /** A capa's polled event: the login it listens on (one of the two). */
  eventTargetCredentialId?: string | null;
  eventTargetOauthConnectionId?: string | null;
  /** A capa's settings, or a finished-event's source and filters. */
  eventConfig: Record<string, TriggerSettingValue>;
  startData: StartDataMapping;
  source: { kind: "agent" | "flow"; id: string; name: string | null } | null;
  /** Only in the answer that created or rotated it: shown once. */
  webhookUrl: string | null;
  createdByMemberId: string | null;
  createdByName: string | null;
  actsForCreator: boolean;
  /** A webhook only: people outside write through it. */
  carriesMessages?: boolean;
  pollStatus: TriggerPollStatus | null;
}

/** What a new trigger is made of (`POST /flows/{id}/triggers`). */
export interface NewFlowTrigger {
  kind: FlowTriggerKind;
  name?: string;
  enabled?: boolean;
  cronExpression?: string;
  timezone?: string;
  eventSource?: string;
  eventType?: string;
  agentId?: string;
  eventConfig?: Record<string, TriggerSettingValue>;
  startData?: StartDataMapping;
  carriesMessages?: boolean;
}

/** A change to one (`PATCH /flow-triggers/{id}`); left out keeps it. Its
 *  kind and event never change: another one is another trigger. */
export interface FlowTriggerChange {
  enabled?: boolean;
  carriesMessages?: boolean;
  name?: string;
  cronExpression?: string;
  timezone?: string;
  eventConfig?: Record<string, TriggerSettingValue>;
  startData?: StartDataMapping;
  /** A capa's event: another of the flow's agents listens. */
  agentId?: string;
  /** A capa's polled event: the login its listener is fixed to now. */
  eventTargetCredentialId?: string;
  eventTargetOauthConnectionId?: string;
}

/** A login a polled trigger listens on, named as the API takes it. */
export interface TriggerLogin {
  credentialId: string | null;
  oauthConnectionId: string | null;
}

export interface TriggerAgent {
  id: string;
  name: string;
}

const keys = {
  list: (flowId: string) => ["flow-triggers", flowId] as const,
};

/** Which picker entry a stored trigger is. */
export function choiceOf(t: Pick<FlowTriggerDTO, "kind" | "eventSource" | "eventType">) {
  if (t.kind !== "event") return t.kind;
  if (t.eventSource === CORE_SOURCE && t.eventType === AGENT_RUN_FINISHED) return "agent_run";
  if (t.eventSource === CORE_SOURCE && t.eventType === FLOW_RUN_FINISHED) return "flow_run";
  return "capa";
}

export function choiceLabel(choice: FlowTriggerChoice, t: Tr): string {
  switch (choice) {
    case "cron":
      return t("Schedule", "Zeitplan");
    case "webhook":
      return t("Webhook", "Webhook");
    case "capa":
      return t("Capa event", "Capa-Ereignis");
    case "agent_run":
      return t("Agent run finished", "Agent-Run beendet");
    case "flow_run":
      return t("Flow finished", "Flow beendet");
  }
}

/** A trigger as a run names its origin: its name, else its kind. */
export function triggerOriginLabel(
  trigger: {
    kind: string;
    name?: string | null;
    eventSource?: string | null;
    eventType?: string | null;
  },
  t: Tr,
): string {
  if (trigger.name) return trigger.name;
  const choice = choiceOf({
    kind: trigger.kind as FlowTriggerKind,
    eventSource: trigger.eventSource ?? null,
    eventType: trigger.eventType ?? null,
  });
  return choiceLabel(choice, t);
}

const SKIP_REASONS: Record<string, [string, string]> = {
  creator_gone: [
    "The person who set it up is no longer a member.",
    "Die Person, die ihn eingerichtet hat, ist kein Mitglied mehr.",
  ],
  creator_token_only: [
    "The person who set it up has no assigned role.",
    "Die Person, die ihn eingerichtet hat, hat keine zugewiesene Rolle.",
  ],
  creator_reach_lost: [
    "The person who set it up may no longer start every agent of the flow.",
    "Die Person, die ihn eingerichtet hat, darf nicht mehr jeden Agenten des Flows starten.",
  ],
  source_not_visible: [
    "The person who set it up may no longer see the runs it listens on.",
    "Die Person, die ihn eingerichtet hat, darf die Runs, auf die er hört, nicht mehr sehen.",
  ],
  too_many_open_runs: [
    "Too many runs it started were still open.",
    "Zu viele Runs, die er gestartet hat, liefen noch.",
  ],
  trigger_depth_exceeded: [
    "The chain of flows starting each other was too long.",
    "Die Kette von Flows, die einander starten, war zu lang.",
  ],
  start_data_too_large: ["The event was too large.", "Das Ereignis war zu groß."],
  flow_archived: ["The flow is archived.", "Der Flow ist archiviert."],
  flow_not_published: [
    "The flow has no published version.",
    "Der Flow hat keine veröffentlichte Version.",
  ],
  flow_not_startable: [
    "The flow's published version cannot start as it is.",
    "Die veröffentlichte Version des Flows kann so nicht starten.",
  ],
  flow_missing: ["The flow no longer exists.", "Den Flow gibt es nicht mehr."],
  agent_missing: ["The listening agent was removed.", "Der zuhörende Agent wurde entfernt."],
  agent_archived: ["The listening agent is archived.", "Der zuhörende Agent ist archiviert."],
  event_target_changed: [
    "The listening agent's login changed.",
    "Die Anmeldung des zuhörenden Agenten hat sich geändert.",
  ],
  agent_paused: [
    "One of the flow's agents is paused; it starts again once the agent resumes.",
    "Einer der Agenten des Flows ist pausiert; er startet wieder, sobald der Agent weiterläuft.",
  ],
  listener_not_in_flow: [
    "The agent it listens through is no longer part of the flow.",
    "Der Agent, über den er zuhört, gehört nicht mehr zum Flow.",
  ],
  settings_incomplete: [
    "Its settings are not complete yet.",
    "Seine Einstellungen sind noch nicht vollständig.",
  ],
};

/** Why a trigger skipped or was paused, readable. */
export function skipReasonLabel(reason: string, t: Tr): string {
  const known = SKIP_REASONS[reason];
  return known ? t(known[0], known[1]) : reason;
}

/** The start fields a trigger's mapping sets, and the event paths it reads
 *  (`event.from`): what the editor's "Available data" offers besides the
 *  fields the flow reads. */
export function triggerStartData(triggers: FlowTriggerDTO[] | undefined): {
  fields: string[];
  eventPaths: string[];
} {
  const fields = new Set<string>();
  const paths = new Set<string>();
  for (const trigger of triggers ?? []) {
    for (const [field, path] of Object.entries(trigger.startData?.map ?? {})) {
      fields.add(field);
      paths.add(path.replace(/^\$\./, ""));
    }
    for (const field of Object.keys(trigger.startData?.fixed ?? {})) fields.add(field);
  }
  return { fields: [...fields].sort(), eventPaths: [...paths].sort() };
}

export function useFlowTriggers(flowId: string | null, enabled = true) {
  return useQuery({
    queryKey: keys.list(flowId ?? ""),
    queryFn: () => api.get<FlowTriggerDTO[]>(`/flows/${encodeURIComponent(flowId!)}/triggers`),
    enabled: !!flowId && enabled,
  });
}

export function useCreateFlowTrigger(flowId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: NewFlowTrigger) =>
      api.post<FlowTriggerDTO>(`/flows/${encodeURIComponent(flowId)}/triggers`, body),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.list(flowId) }),
  });
}

export function useUpdateFlowTrigger(flowId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, ...change }: FlowTriggerChange & { id: string }) =>
      api.patch<FlowTriggerDTO>(`/flow-triggers/${encodeURIComponent(id)}`, change),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.list(flowId) }),
  });
}

export function useDeleteFlowTrigger(flowId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.delete<void>(`/flow-triggers/${encodeURIComponent(id)}`),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.list(flowId) }),
  });
}

/** A new secret URL; the answer carries it, shown once. */
export function useRotateFlowTriggerWebhook(flowId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) =>
      api.post<FlowTriggerDTO>(`/flow-triggers/${encodeURIComponent(id)}/webhook-token`, {}),
    onSuccess: () => qc.invalidateQueries({ queryKey: keys.list(flowId) }),
  });
}

/** The events a flow's trigger may listen on (`GET /trigger-events`, asked
 *  through the flow): for whoever may change this flow's triggers, a
 *  `flow_manage` seat too. */
export function useFlowTriggerEvents(flowId: string) {
  return useQuery({
    queryKey: ["flow-trigger-events", flowId],
    queryFn: () =>
      api.get<TriggerEventDTO[]>(`/flows/${encodeURIComponent(flowId)}/trigger-events`),
    staleTime: 60_000,
  });
}

/** The flow's agents a capa's event may listen through: those with a login
 *  for its capa. */
export function useFlowTriggerListeners(
  flowId: string,
  event: { source: string; type: string } | null,
) {
  return useQuery({
    queryKey: ["flow-trigger-listeners", flowId, event?.source, event?.type],
    queryFn: () =>
      api.get<TriggerAgent[]>(
        `/flows/${encodeURIComponent(flowId)}/trigger-listeners?${new URLSearchParams({
          eventSource: event!.source,
          eventType: event!.type,
        }).toString()}`,
      ),
    enabled: !!event,
  });
}

/** The agents whose finished runs may start a flow: those whose runs the
 *  caller may see (the core.agents choices). */
export function useFlowTriggerSourceAgents(enabled: boolean) {
  return useQuery({
    queryKey: ["flow-trigger-sources", "agents"],
    queryFn: () => api.get<TriggerAgent[]>("/flow-trigger-sources/agents"),
    enabled,
    staleTime: 30_000,
  });
}

/** `value` as JSON with its keys sorted: two settings objects compare
 *  equal whatever order their keys were written in. */
function canonical(value: unknown): string {
  return JSON.stringify(value, (_key, v: unknown) =>
    v && typeof v === "object" && !Array.isArray(v)
      ? Object.fromEntries(
          Object.entries(v as Record<string, unknown>).sort(([a], [b]) => a.localeCompare(b)),
        )
      : v,
  );
}

/** What an edit changes: only the fields that differ from the trigger.
 *  `eventConfig` is compared with `initialConfig` (what the form started
 *  from) when given, else with the trigger's; a new `login` is sent only
 *  when the listener stays, since another listener brings its own. */
export function editChange(
  trigger: Pick<
    FlowTriggerDTO,
    | "name"
    | "startData"
    | "cronExpression"
    | "kind"
    | "eventConfig"
    | "listeningAgentId"
    | "eventTargetCredentialId"
    | "eventTargetOauthConnectionId"
  >,
  edited: {
    name: string;
    startData: StartDataMapping;
    cron: string;
    eventConfig?: Record<string, TriggerSettingValue>;
    initialConfig?: Record<string, TriggerSettingValue>;
    agentId?: string;
    login?: TriggerLogin | null;
  },
): FlowTriggerChange {
  const change: FlowTriggerChange = {};
  if (edited.name.trim() !== (trigger.name ?? "")) change.name = edited.name.trim();
  if (JSON.stringify(edited.startData) !== JSON.stringify(trigger.startData))
    change.startData = edited.startData;
  if (trigger.kind === "cron" && edited.cron.trim() !== (trigger.cronExpression ?? ""))
    change.cronExpression = edited.cron.trim();
  if (
    edited.eventConfig !== undefined &&
    canonical(edited.eventConfig) !== canonical(edited.initialConfig ?? trigger.eventConfig)
  )
    change.eventConfig = edited.eventConfig;
  const moves = !!edited.agentId && edited.agentId !== (trigger.listeningAgentId ?? "");
  if (moves) change.agentId = edited.agentId;
  const login = edited.login;
  if (
    !moves &&
    login &&
    ((login.credentialId ?? null) !== (trigger.eventTargetCredentialId ?? null) ||
      (login.oauthConnectionId ?? null) !== (trigger.eventTargetOauthConnectionId ?? null))
  ) {
    if (login.credentialId) change.eventTargetCredentialId = login.credentialId;
    else if (login.oauthConnectionId) change.eventTargetOauthConnectionId = login.oauthConnectionId;
  }
  return change;
}
