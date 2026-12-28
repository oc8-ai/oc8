// What the signed-in person watches in the company overview (`/world/watches`). It is
// theirs alone, like an appointment of their own: kept under their id, only while it is on
// the screen, and never in the browser's cache on the disk.
import {
  useInfiniteQuery,
  useIsMutating,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";

import { api } from "@/lib/api";
import { notificationKeys, type NotificationPageDTO } from "@/lib/notifications-api";
import {
  ANSWER,
  WORLD_MAP,
  pathWith,
  usePerson,
  type WorldCard,
  type WorldHistory,
} from "@/lib/world-map-api";

/** Something that happens at a record of a kind. `what` as in `WorldLine`. */
export interface WatchEvent {
  kind: string;
  what: string;
}

/** Only while a record of the kind is linked; `open`: only one that is open. */
export interface WatchLink {
  kind: string;
  open: boolean;
}

export interface WorldWatch {
  id: string;
  /** Without a `record`, a thing is hidden from the person or gone: which, is not told. */
  on: { kind: "thing" | "list"; record: WorldCard | null; listKind: string | null };
  events: WatchEvent[];
  openOnly: boolean;
  link: WatchLink | null;
  /** In their own words. */
  name: string | null;
  /** Their own login may be asked while they are away. */
  ownLogin: boolean;
  /** A system refused it: it is not asked with again until the person has renewed it. */
  ownLoginRefused: boolean;
  state: "on" | "nothing_found" | "ended";
  /** Since when there is something they were told of and have not looked at. */
  newSince: string | null;
  /** Whom it starts. null: it tells them. Without a name: an agent the list of the agents
   *  does not show them any more. */
  agent: { id: string; name: string | null } | null;
  /** false: it starts an agent that may not see the entry, or what happened last. null: it
   *  starts none, or one they may not start. */
  agentFinds: boolean | null;
  /** Why it starts nothing now. What happens meanwhile is not caught up. */
  agentRests: "not_allowed" | "only_by_hand" | "paused" | null;
}

/** At one thing or on one list. It tells them, or starts an agent. */
export type NewWatch = ({ refId: string } | { listKind: string; openOnly: boolean }) & {
  events: WatchEvent[];
  link: WatchLink | null;
} & ({ ownLogin: boolean } | { agentId: string; task: string });

/** What can be watched there, as the connected systems declare it: of the kinds the person
 *  may see, and never whether there is anything of these. */
export interface WatchChoices {
  events: { kind: string; what: string[] }[];
  /** What can be linked. `hasOpen`: its records can be open. */
  links: { kind: string; hasOpen: boolean }[];
}

const watchesKey = (person: string | null) => [...WORLD_MAP, person, "watches"] as const;
const newsKey = (person: string | null) => [...WORLD_MAP, person, "watch-news"] as const;
const watchPath = (id: string) => `/world/watches/${encodeURIComponent(id)}`;
const read = <T>(path: string) => api.get<T>(path, { cache: "no-store" });

export function useWorldWatches() {
  const person = usePerson();
  return useQuery({
    ...ANSWER,
    queryKey: watchesKey(person),
    queryFn: () => read<WorldWatch[]>("/world/watches"),
    enabled: person !== null,
  });
}

export function useWatchChoices(at: { refId: string } | { listKind: string }, wanted: boolean) {
  const person = usePerson();
  return useQuery({
    ...ANSWER,
    queryKey: [...WORLD_MAP, person, "watch-choices", at],
    queryFn: () => read<WatchChoices>(pathWith("/world/watches/choices", { ...at })),
    enabled: person !== null && wanted,
  });
}

/** What happened at one of them, the newest first. */
export function useWatchNews(id: string) {
  const person = usePerson();
  return useInfiniteQuery({
    ...ANSWER,
    // Not under the watches: how they stand is asked for again without this.
    queryKey: [...newsKey(person), id],
    queryFn: ({ pageParam }) =>
      read<WorldHistory>(pathWith(`${watchPath(id)}/news`, { cursor: pageParam })),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.cursor,
    enabled: person !== null,
  });
}

/** A notice says that something is new. What is not on the screen is read when it is.
 *  Whoever is signed in: the bell is on every page and need not ask who that is. */
export function useReadWatchesAnew() {
  const qc = useQueryClient();
  return () =>
    void qc.invalidateQueries({
      queryKey: WORLD_MAP,
      predicate: ({ queryKey }) => queryKey[2] === "watches" || queryKey[2] === "watch-news",
    });
}

export function useNewWatch() {
  const person = usePerson();
  const qc = useQueryClient();
  const mutationKey = [...WORLD_MAP, person, "new-watch"];
  const make = useMutation({
    mutationKey,
    mutationFn: (watch: NewWatch) => api.post<WorldWatch>("/world/watches", watch),
    // Offline it fails at once: nobody expects it to happen later.
    networkMode: "always",
    // Also after a failure: it may be there. Not waited for.
    onSettled: () => void qc.invalidateQueries({ queryKey: watchesKey(person) }),
  });
  return {
    ...make,
    isSaving: useIsMutating({ mutationKey }) > 0,
    /** At this moment: a click may come before the button knows. */
    isOnItsWay: () => qc.isMutating({ mutationKey }) > 0,
  };
}

/** Ends a watch, or takes back that the own login may be used for it. */
export function useChangeWatch() {
  const person = usePerson();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, change }: { id: string; change: "end" | "no-own-login" }) => {
      if (change === "end") await api.delete<void>(watchPath(id));
      else await api.patch<WorldWatch>(watchPath(id), { ownLogin: false });
    },
    // Offline it fails at once: nobody expects it to happen later.
    networkMode: "always",
    onSettled: () => qc.invalidateQueries({ queryKey: watchesKey(person) }),
  });
}

/** The person has seen the news of a watch: its notice is read, wherever they came from. */
export function useWatchLookedAt() {
  const person = usePerson();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (id: string) => {
      const asked = { unread: "true", kind: "world.watch", limit: "50" };
      let cursor: string | null = null;
      do {
        const page: NotificationPageDTO = await api.get(
          pathWith("/notifications", { ...asked, cursor }),
        );
        // A watch has one at most.
        const its = page.items.find((one) => one.subjectId === id);
        if (its) return api.post<void>(`/notifications/${encodeURIComponent(its.id)}/read`);
        cursor = page.nextCursor;
      } while (cursor !== null);
    },
    onSuccess: (_, id) => {
      void qc.invalidateQueries({ queryKey: notificationKeys.all });
      void qc.invalidateQueries({ queryKey: watchesKey(person) });
      // What was told between reading them and this got no notice of its own.
      void qc.invalidateQueries({ queryKey: [...newsKey(person), id] });
    },
  });
}
