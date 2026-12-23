// Data rights for administrators (`/data-rights`): which areas of a system a
// department sees without a login of its own, what one person reaches and
// through which agent, and the agents that wait for a decision. Every route
// needs tenant-wide `department:manage`; without it nothing here is asked for.
import { useCallback } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, ApiError, retryUnlessRefused } from "@/lib/api";
import { governanceQuery, useMay } from "@/lib/governance-hooks";

type T = (en: string, de?: string) => string;

export interface Named {
  id: string;
  name: string;
}

export interface DataSystem {
  toolKey: string;
  label: string;
  /** Several systems have the name, so no release under it applies. */
  nameShared: boolean;
}

export interface DepartmentSystem extends DataSystem {
  areas: { area: string; released: boolean }[];
}

export interface DepartmentDataRights extends Named {
  systems: DepartmentSystem[];
}

export interface ReachingAgent extends Named {
  isAssistant: boolean;
  areas: { area: string; reason: string }[];
  /** Why it also answers with what no area lists; null: it does not. */
  everythingReason: string | null;
  /** It shows more than the person's departments and login do. */
  further: boolean;
}

export interface MemberSystem extends DataSystem {
  ownLogin: boolean;
  areas: { area: string; departments: Named[] }[];
  agents: ReachingAgent[];
}

export interface MemberDataRights extends Named {
  systems: MemberSystem[];
}

export interface AgentRelease {
  areas: string[];
  departmentIds: string[];
  /** Also the outside people the agent talks to. */
  conversations: boolean;
}

export interface ReviewedSystem extends DataSystem {
  areas: string[];
  release: AgentRelease;
}

/** An enabled webhook that does not say people write through it: what comes in
 *  there is automatic work, which no decision about the agent limits. */
export interface UnmarkedWebhook {
  id: string;
  name: string | null;
  /** The flow it starts, which runs the agent; null: the agent's own. */
  flow: Named | null;
}

export interface AgentDataRights extends Named {
  department: Named | null;
  /** null: no review runs. */
  reviewUntil: string | null;
  systems: ReviewedSystem[];
  departments: (Named & { canAsk: number; members: number })[];
  /** How many people in no department can ask it. */
  withoutDepartment: number;
  /** It answers people outside the organisation. */
  outside: boolean;
  webhooks: UnmarkedWebhook[];
}

export interface SystemReleases extends DataSystem {
  departments: (Named & { areas: string[] })[];
  agents: (Named & { areas: string[]; departments: Named[]; conversations: boolean })[];
  /** Whether they go with the connection asked about; null: none was. */
  lostOnDelete: boolean | null;
  /** The setup may point the system at another server; then they go too. */
  targetMayChange: boolean;
}

/** On an agent: everything it reaches, also what no area lists. On a
 *  department: the one area of a system that names no areas. */
export const ALL_AREAS = "all";

const KNOWN_AREAS = ["contacts", "sales", "accounting", "support", "projects", ALL_AREAS];

export function isKnownArea(area: string): boolean {
  return KNOWN_AREAS.includes(area);
}

export function areaLabel(area: string, t: T): string {
  switch (area) {
    case "contacts":
      return t("Contacts", "Kontakte");
    case "sales":
      return t("Sales", "Vertrieb");
    case "accounting":
      return t("Accounting", "Buchhaltung");
    case "support":
      return t("Support", "Support");
    case "projects":
      return t("Projects", "Projekte");
    case ALL_AREAS:
      return t("Everything", "Alles");
    default:
      return t("Another area", "Ein anderer Bereich");
  }
}

/** Several areas in one line; two this app does not know read as one. */
export function areaList(areas: readonly string[], t: T): string {
  return [...new Set(areas.map((area) => areaLabel(area, t)))].join(", ");
}

/** The code of a `/data-rights` refusal (`{detail: {code}}`), if it has one. */
export function refusalCode(error: unknown): string | null {
  if (!(error instanceof ApiError)) return null;
  const detail = (error.body as { detail?: unknown } | null | undefined)?.detail;
  const code = (detail as { code?: unknown } | null | undefined)?.code;
  return typeof code === "string" ? code : null;
}

/** What a person can do about a name several systems have; no page renames a
 *  connection. An own server is the simple case. A shipped capa's removed
 *  connection may come back while the capa is on, and switched off it is
 *  refused as long as the other system has releases (`claim_capa_names`). */
export function nameSharedText(t: T): string {
  return t(
    "Several systems have this name, so nothing can be released. If one of them is a server of your own, remove it and set it up again under another name. If both come from capas, switch one capa off and then remove its connection of this name. No agent can use that capa then, and what was set up on that connection is lost. As long as anything is released under this name, the capa cannot be switched on again. Either way, earlier releases under this name are gone.",
    "Mehrere Systeme haben diesen Namen, deshalb lässt sich nichts freigeben. Ist eines davon ein eigener Server, entferne ihn und richte ihn unter einem anderen Namen neu ein. Kommen beide aus Capas, schalte eine Capa aus und entferne dann ihre Verbindung mit diesem Namen. Kein Agent kann diese Capa dann noch nutzen, und was an dieser Verbindung eingerichtet war, geht verloren. Solange unter diesem Namen etwas freigegeben ist, lässt sich die Capa nicht wieder einschalten. Frühere Freigaben unter diesem Namen sind in beiden Fällen weg.",
  );
}

/** Why something was not saved, for a person; never the raw code. */
export function refusalText(error: unknown, t: T): string {
  switch (refusalCode(error)) {
    case "name_shared":
      return nameSharedText(t);
    case "changed":
      return t(
        "Somebody changed the releases meanwhile. This is how they are now.",
        "Jemand hat die Freigaben inzwischen geändert. Hier steht der jetzige Stand.",
      );
    case "unknown_system":
      return t("This system no longer exists.", "Dieses System gibt es nicht mehr.");
    case "unknown_department":
      return t(
        "One of the departments no longer exists.",
        "Eine der Abteilungen gibt es nicht mehr.",
      );
    case "unknown_agent":
      return t("This agent no longer exists.", "Diesen Agenten gibt es nicht mehr.");
    case "unknown_area":
      return t(
        "This system no longer has one of the areas.",
        "Einen der Bereiche gibt es in diesem System nicht mehr.",
      );
    case "no_audience":
      return t("Choose who gets the data.", "Wähle, wer die Daten bekommt.");
    default:
      return t("Please try again.", "Bitte versuch es noch einmal.");
  }
}

const ROOT = ["data-rights"] as const;
const keys = {
  department: (id: string) => [...ROOT, "department", id] as const,
  member: (id: string) => [...ROOT, "member", id] as const,
  review: () => [...ROOT, "review"] as const,
  agent: (id: string) => [...ROOT, "agent", id] as const,
};

const systemPath = (toolKey: string) => encodeURIComponent(toolKey);
const departmentPath = (id: string) => `/data-rights/departments/${encodeURIComponent(id)}`;

/** Whether the caller administers data rights: tenant-wide, never by a seat. */
export function useMayManageDataRights(): boolean {
  return useMay()("department:manage");
}

export function useDepartmentDataRights(departmentId: string) {
  return useQuery({
    queryKey: keys.department(departmentId),
    queryFn: () => api.get<DepartmentDataRights>(departmentPath(departmentId)),
    enabled: useMayManageDataRights(),
    retry: retryUnlessRefused,
  });
}

/** Switches ONE area of a system as the page shows it. A save replaces all of
 *  its areas, so it names those the person saw switched on (`seen`): the
 *  server refuses it (`changed`) when others are by now. */
export function useSwitchArea(departmentId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      system,
      area,
      released,
    }: {
      system: DepartmentSystem;
      area: string;
      released: boolean;
    }) => {
      const seen = system.areas.filter((one) => one.released).map((one) => one.area);
      const others = seen.filter((one) => one !== area);
      return api.put<void>(`${departmentPath(departmentId)}/${systemPath(system.toolKey)}`, {
        areas: released ? [...others, area] : others,
        seen,
      });
    },
    onSettled: () => qc.invalidateQueries({ queryKey: ROOT }),
  });
}

/** `open`: asked for only once somebody wants to see it; with many agents the
 *  answer takes seconds. */
export function useMemberDataRights(memberId: string, open: boolean) {
  const may = useMayManageDataRights();
  return useQuery({
    queryKey: keys.member(memberId),
    queryFn: () =>
      api.get<MemberDataRights>(`/data-rights/members/${encodeURIComponent(memberId)}`),
    enabled: may && open,
    retry: retryUnlessRefused,
  });
}

export function useAgentsUnderReview() {
  return useQuery({
    queryKey: keys.review(),
    queryFn: () => api.get<AgentDataRights[]>("/data-rights/review"),
    enabled: useMayManageDataRights(),
    retry: retryUnlessRefused,
  });
}

const agentPath = (id: string) => `/data-rights/agents/${encodeURIComponent(id)}`;

/** Ends the agent's review: from then on only releases and own logins count. */
export function useEnforceAgent() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (agentId: string) => api.post<void>(`${agentPath(agentId)}/enforce`),
    onSettled: () => qc.invalidateQueries({ queryKey: ROOT }),
  });
}

/** What one agent gives whom, at any time. null: not for an administrator to
 *  decide (an agent of somebody's personal department). */
export function useAgentDataRights(agentId: string) {
  return useQuery({
    queryKey: keys.agent(agentId),
    queryFn: async () => {
      try {
        return await api.get<AgentDataRights>(agentPath(agentId));
      } catch (error) {
        if (refusalCode(error) === "unknown_agent") return null;
        throw error;
      }
    },
    enabled: useMayManageDataRights(),
    retry: retryUnlessRefused,
  });
}

/** What was not saved (`failed`), or, `failed` empty, why ending the review
 *  failed. `saved`: the systems that were. */
export class ReleaseFailed extends Error {
  constructor(
    readonly saved: string[],
    readonly failed: { label: string; error: unknown }[],
    readonly ending?: unknown,
  ) {
    super("release failed");
    this.name = "ReleaseFailed";
  }
}

/** The agent is not as the person saw it, so the rest was not saved. */
export class ReleaseStale extends Error {
  constructor(
    readonly why: "changed" | "review_ended",
    /** The labels of the systems saved before that showed. */
    readonly saved: string[],
    /** How it is now; null: that could not be read. */
    readonly now: AgentDataRights | null,
  ) {
    super("release stale");
    this.name = "ReleaseStale";
  }
}

const releaseKey = ({ areas, departmentIds, conversations }: AgentRelease) =>
  JSON.stringify([[...areas].sort(), [...departmentIds].sort(), conversations]);

export const sameRelease = (a: AgentRelease, b: AgentRelease) => releaseKey(a) === releaseKey(b);

/** Whether `now` is what the person saw, for every system. */
function staleSince(saw: AgentDataRights, now: AgentDataRights): ReleaseStale["why"] | null {
  if (saw.reviewUntil !== null && now.reviewUntil === null) return "review_ended";
  const keys = (agent: AgentDataRights) =>
    agent.systems
      .map((one) => `${one.toolKey} ${one.nameShared} ${releaseKey(one.release)}`)
      .sort()
      .join("\n");
  return keys(saw) === keys(now) ? null : "changed";
}

/** Saves the systems of `saw` the person changed, each for itself, and with
 *  `endReview` then ends the agent's review. Nothing is sent when the agent is
 *  no longer as they saw it, and the server holds each save against it too
 *  (`ReleaseStale`). With a system that was not saved the review goes on, or
 *  the agent would stop answering there (`ReleaseFailed`). */
export function useReleaseAgent() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({
      saw,
      changed,
      endReview,
    }: {
      saw: AgentDataRights;
      changed: { system: ReviewedSystem; release: AgentRelease }[];
      endReview: boolean;
    }) => {
      const path = agentPath(saw.id);
      const now = await api.get<AgentDataRights>(path);
      const stale = staleSince(saw, now);
      if (stale) throw new ReleaseStale(stale, [], now);
      const inReview = saw.reviewUntil !== null;
      const saved: ReviewedSystem[] = [];
      const failed: { label: string; error: unknown }[] = [];
      for (const { system, release } of changed) {
        try {
          await api.put<void>(`${path}/${systemPath(system.toolKey)}`, {
            ...release,
            seen: { ...system.release, inReview },
          });
          saved.push(system);
        } catch (error) {
          const code = refusalCode(error);
          if (code === "changed" || code === "review_ended") {
            const labels = saved.map((one) => one.label);
            const present = await api.get<AgentDataRights>(path).catch(() => null);
            throw new ReleaseStale(code, labels, present);
          }
          failed.push({ label: system.label, error });
        }
      }
      const keys = saved.map((one) => one.toolKey);
      if (failed.length > 0) throw new ReleaseFailed(keys, failed);
      if (!endReview) return;
      try {
        await api.post<void>(`${path}/enforce`);
      } catch (error) {
        throw new ReleaseFailed(keys, [], error);
      }
    },
    onSettled: () => qc.invalidateQueries({ queryKey: ROOT }),
  });
}

const releasesPath = (toolKey: string) => `/data-rights/systems/${systemPath(toolKey)}/releases`;

export type LostReleases = Pick<SystemReleases, "departments" | "agents">;

/** Who loses a release when `connection` is deleted: null when nobody does,
 *  "unknown" when that could not be found out. Asks nothing without the
 *  permission. */
export function useLostOnDelete() {
  const qc = useQueryClient();
  return useCallback(
    async (connection: { id: string; name: string }): Promise<LostReleases | "unknown" | null> => {
      try {
        // Waited for: a click before the permissions arrive must not pass for
        // "nothing is lost".
        const { callerPermissions } = await qc.ensureQueryData(governanceQuery);
        if (!callerPermissions?.includes("department:manage")) return null;
        const found = await api.get<SystemReleases>(
          `${releasesPath(connection.name)}?connectionId=${encodeURIComponent(connection.id)}`,
        );
        if (found.departments.length === 0 && found.agents.length === 0) return null;
        return found.lostOnDelete === false ? null : found;
      } catch (error) {
        // Not a system that holds data: nothing is released under its name.
        return refusalCode(error) === "unknown_system" ? null : "unknown";
      }
    },
    [qc],
  );
}

/** Who holds a release for the system, for a warning before its setup is
 *  saved. `toolKey` null: nothing to ask. */
export function useSystemReleases(toolKey: string | null) {
  const may = useMayManageDataRights();
  return useQuery({
    queryKey: [...ROOT, "releases", toolKey],
    queryFn: async () => {
      try {
        return await api.get<SystemReleases>(releasesPath(toolKey!));
      } catch (error) {
        if (refusalCode(error) === "unknown_system") return null;
        throw error;
      }
    },
    enabled: may && toolKey !== null,
    retry: retryUnlessRefused,
  });
}
