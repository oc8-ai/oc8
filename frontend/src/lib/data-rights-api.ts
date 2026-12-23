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

export interface ReviewedAgent extends Named {
  department: Named | null;
  reviewUntil: string;
  systems: ReviewedSystem[];
  departments: (Named & { canAsk: number; members: number })[];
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

/** Why something was not saved, for a person; never the raw code. */
export function refusalText(error: unknown, t: T): string {
  switch (refusalCode(error)) {
    case "name_shared":
      return t(
        "Several systems have this name. Rename one of them first.",
        "Mehrere Systeme haben diesen Namen. Benenne zuerst eines davon um.",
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

/** Switches ONE area. A save replaces all of the system's areas, so the others
 *  are taken as stored now, not as this page last saw them: an area somebody
 *  withdrew meanwhile must not come back without anybody asking for it. */
export function useSwitchArea(departmentId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (change: { toolKey: string; area: string; released: boolean }) => {
      const now = await api.get<DepartmentDataRights>(departmentPath(departmentId));
      const stored = now.systems.find((system) => system.toolKey === change.toolKey);
      const areas = (stored?.areas ?? [])
        .filter((one) => one.released && one.area !== change.area)
        .map((one) => one.area);
      if (change.released) areas.push(change.area);
      await api.put<void>(`${departmentPath(departmentId)}/${systemPath(change.toolKey)}`, {
        areas,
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
    queryFn: () => api.get<ReviewedAgent[]>("/data-rights/review"),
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

/** One system's save was refused, or ending the review was (`failed` empty). */
export class ReleaseFailed extends Error {
  constructor(
    readonly failed: { label: string; error: unknown }[],
    readonly ending?: unknown,
  ) {
    super("release failed");
    this.name = "ReleaseFailed";
  }
}

/** Saves the agent's releases, each system for itself, and then ends its
 *  review. Fails with `ReleaseFailed`; with a system that was not saved the
 *  review goes on, or the agent would stop answering there. */
export function useReleaseAgent() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (change: {
      agentId: string;
      releases: { toolKey: string; label: string; release: AgentRelease }[];
    }) => {
      const failed: { label: string; error: unknown }[] = [];
      for (const { toolKey, label, release } of change.releases) {
        try {
          await api.put<void>(`${agentPath(change.agentId)}/${systemPath(toolKey)}`, release);
        } catch (error) {
          failed.push({ label, error });
        }
      }
      if (failed.length > 0) throw new ReleaseFailed(failed);
      try {
        await api.post<void>(`${agentPath(change.agentId)}/enforce`);
      } catch (error) {
        throw new ReleaseFailed([], error);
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
