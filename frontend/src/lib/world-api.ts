// The company overview for administrators (`/world/sources`): what taking a
// system in would read and who sees it, and the systems that are in it. No
// answer carries a record. Every route needs `world:manage`; without it
// nothing here is asked for.
import { useMutation, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";

import { api } from "@/lib/api";
import { connectionKeys } from "@/lib/connections";
import type { Named } from "@/lib/data-rights-api";
import { useMay } from "@/lib/governance-hooks";
import { WORLD_MAP } from "@/lib/world-map-api";

/** Every code of `oc8.world.problems`; `problemText` has a text for each. */
export const WORLD_PROBLEMS = [
  "unknown_connection",
  "unknown_login",
  "unknown_source",
  "already_answered",
  "already_on",
  "no_map",
  "personal_login",
  "wrong_login",
  "busy",
  "no_answer",
  "not_enabled",
  "place_changed",
  "unreachable",
  "update_required",
  "kind_not_readable",
  "login_incomplete",
  "login_missing",
  "login_refused",
  "incomplete",
  "many_gone",
] as const;
export type WorldProblem = (typeof WORLD_PROBLEMS)[number];

/** Exactly one of the two. */
export type LoginChoice = { credentialId: string } | { oauthConnectionId: string };

export const loginChoice = (login: { kind: string; id: string }): LoginChoice =>
  login.kind === "oauth" ? { oauthConnectionId: login.id } : { credentialId: login.id };

export interface WorldKindPreview {
  entity: string;
  kind: string;
  fields: string[];
  /** How many the login can read, so at most so many; null: see `problem`. */
  count: number | null;
  problem: WorldProblem | null;
}

export interface WorldAreaPreview {
  area: string;
  kinds: WorldKindPreview[];
  /** Whose people see it now, without a login of their own. */
  departments: Named[];
}

export interface WorldPreview {
  areas: WorldAreaPreview[];
  /** Several systems have the name, so no release under it applies. */
  nameShared: boolean;
  /** The login leads to another address or database than what was read so far,
   *  which is then removed and read anew. */
  elsewhere: boolean;
}

export interface WorldSource {
  id: string;
  connectionId: string;
  name: string;
  credentialId: string | null;
  oauthConnectionId: string | null;
  /** The login's name; null once it was removed. */
  login: string | null;
  state: "filling" | "live" | "paused" | "failed";
  problem: WorldProblem | null;
  done: number;
  /** null: not known yet. */
  total: number | null;
  /** Everything is at least as new as this; null: not all was read yet. */
  updatedAt: string | null;
}

// Under the connections: a login that is changed or removed changes these too.
const SOURCES = [...connectionKeys.all, "world"] as const;

/** Whether there is an overview at all may have changed too, and with it the menu. */
const sourcesChanged = (qc: QueryClient) =>
  Promise.all(
    [SOURCES, WORLD_MAP].map((queryKey) => qc.invalidateQueries({ queryKey: [...queryKey] })),
  );

/** How soon to ask again: a running one may have met a problem meanwhile. */
export function refreshEvery(sources: WorldSource[] | undefined): number | false {
  if (!Array.isArray(sources)) return false;
  if (sources.some((one) => one.state === "filling")) return 5_000;
  return sources.some((one) => one.state === "live") ? 60_000 : false;
}

/** Whether the caller switches systems on and off here. */
export function useMayManageWorld(): boolean {
  return useMay()("world:manage");
}

export function useWorldSources(enabled = true) {
  const may = useMayManageWorld();
  return useQuery({
    queryKey: SOURCES,
    queryFn: () => api.get<WorldSource[]>("/world/sources"),
    enabled: may && enabled,
    refetchInterval: (query) => refreshEvery(query.state.data),
  });
}

/** Asks the system itself, which can take a minute: once per opened step, and
 *  never answered from an earlier one. */
export function useWorldPreview(connectionId: string, login: LoginChoice) {
  return useQuery({
    queryKey: ["world-preview", connectionId, login],
    queryFn: () => api.post<WorldPreview>("/world/sources/preview", { connectionId, ...login }),
    retry: false,
    gcTime: 0,
    staleTime: Number.POSITIVE_INFINITY,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
}

export function useSwitchOnSource() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { connectionId: string } & LoginChoice) =>
      api.post<WorldSource>("/world/sources", body),
    onSettled: () => sourcesChanged(qc),
  });
}

/** `paused` false goes on, also after a problem. `confirmGone`: the many
 *  records that are gone there (`many_gone`) may go here too. */
export type SourceChange = { paused: boolean } | { confirmGone: true } | LoginChoice;

export function useChangeSource(id: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (change: SourceChange) =>
      api.patch<WorldSource>(`/world/sources/${encodeURIComponent(id)}`, change),
    onSettled: () => sourcesChanged(qc),
  });
}

export function useSwitchOffSource(id: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => api.delete<void>(`/world/sources/${encodeURIComponent(id)}`),
    onSettled: () => sourcesChanged(qc),
  });
}
