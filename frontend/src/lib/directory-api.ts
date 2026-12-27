// Who's who (`/directory`): name, department and job title of the colleagues for who may
// see the company overview, and the switch, the entries and the reading from Microsoft for
// who manages the members. Kept under the person's id, only while it is on the screen.
import { useEffect } from "react";
import {
  useInfiniteQuery,
  useIsMutating,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";

import { api, retryUnlessRefused } from "@/lib/api";
import { refusalCode } from "@/lib/data-rights-api";
import { useMay } from "@/lib/governance-hooks";
import { ANSWER, pathWith, usePerson } from "@/lib/world-map-api";

/** All that is ever told of a colleague. */
export interface Colleague {
  id: string;
  name: string;
  department: string | null;
  jobTitle: string | null;
}

/** For who manages them. */
export interface DirectoryEntry {
  id: string;
  /** null: a hidden person whose name is not kept, whatever the `source`. */
  name: string | null;
  department: string | null;
  jobTitle: string | null;
  hidden: boolean;
  source: "hand" | "fetched";
}

/** How the reading from Microsoft stands. */
export interface DirectorySource {
  state: "waiting" | "reading" | "ready" | "needs_consent" | "asks" | "failed";
  /** Of the last reading that was taken over, and how many are known from it. */
  readAt: string | null;
  people: number;
  /** Only with `asks`: how many the last reading had, fewer than half. */
  found: number | null;
}

export interface DirectorySettings {
  enabled: boolean;
  /** null: no login of the organisation could read a directory. */
  source: DirectorySource | null;
}

/** What may be typed. An address and a member are never given out again. */
export interface TypedEntry {
  name: string;
  department: string | null;
  jobTitle: string | null;
  mail: string | null;
  memberId: string | null;
}

interface Page<T> {
  items: T[];
  cursor: string | null;
}

const DIRECTORY = ["directory"] as const;

export const useMayManageDirectory = () => useMay()("member:manage");

/** Whether the person has the directory. The menu asks, so it is kept over every change of
 *  page, and of the answer only this: nobody's name. */
export function useDirectoryOn(asks = true) {
  const person = usePerson();
  const may = useMay()("world:view");
  return useQuery({
    queryKey: [...DIRECTORY, person, "on"],
    queryFn: async () => {
      try {
        await api.get<Page<Colleague>>("/directory?limit=1");
        return true;
      } catch (error) {
        if (refusalCode(error) === "nothing_to_see") return false;
        throw error;
      }
    },
    enabled: asks && person !== null && may,
    gcTime: 0,
    staleTime: (query) => (query.state.data ? 5 * 60_000 : 30_000),
    retry: retryUnlessRefused,
  });
}

/** Whether to lead the person there: who manages it always has it, everybody else while it
 *  is on. */
export function useHasDirectory(): boolean {
  const mayManage = useMayManageDirectory();
  const maySee = useMay()("world:view");
  const { data } = useDirectoryOn(!mayManage);
  return mayManage || (maySee && data === true);
}

/** A list page by page; `word` undefined: all of it. */
function usePages<T extends { id: string }>(path: string, word: string | undefined) {
  const person = usePerson();
  const qc = useQueryClient();
  const query = useInfiniteQuery({
    ...ANSWER,
    queryKey: [...DIRECTORY, person, path, word ?? null],
    queryFn: ({ pageParam }) => api.get<Page<T>>(pathWith(path, { q: word, cursor: pageParam })),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.cursor,
    enabled: person !== null,
  });
  const { data, error } = query;
  useEffect(() => {
    const code = refusalCode(error);
    if (code === "bad_cursor") {
      void qc.resetQueries({ queryKey: [...DIRECTORY, person, path, word ?? null], exact: true });
    } else if (code === "nothing_to_see") {
      // Switched off meanwhile.
      void qc.invalidateQueries({ queryKey: [...DIRECTORY, person, "on"] });
    }
  }, [error, qc, person, path, word]);
  const items = data?.pages.flatMap((page) => page.items);
  // One that changed meanwhile may be on two pages.
  return { ...query, items: items && [...new Map(items.map((one) => [one.id, one])).values()] };
}

export const useColleagues = (word: string | undefined) => usePages<Colleague>("/directory", word);

export const useDirectoryEntries = (word: string | undefined) =>
  usePages<DirectoryEntry>("/directory/entries", word);

/** Asked for again while something is going on there. */
export function useDirectorySettings() {
  const person = usePerson();
  const may = useMayManageDirectory();
  return useQuery({
    queryKey: [...DIRECTORY, person, "settings"],
    queryFn: () => api.get<DirectorySettings>("/directory/settings"),
    enabled: person !== null && may,
    gcTime: 0,
    retry: retryUnlessRefused,
    refetchInterval: ({ state: { data } }) => {
      if (!data?.enabled || !data.source) return false;
      const { state } = data.source;
      if (state === "waiting" || state === "reading") return 5_000;
      return state === "failed" ? 60_000 : false;
    },
  });
}

/** Reads both lists anew. */
export function useReadDirectoryAnew() {
  const person = usePerson();
  const qc = useQueryClient();
  return () =>
    Promise.all(
      ["/directory", "/directory/entries"].map((path) =>
        qc.invalidateQueries({ queryKey: [...DIRECTORY, person, path] }),
      ),
    );
}

/** A change that answers how the directory stands afterwards. */
function useSettingsChange<T>(change: (to: T) => Promise<DirectorySettings>) {
  const person = usePerson();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: change,
    // Offline it fails at once: nobody expects it to happen later.
    networkMode: "always",
    onSuccess: (now) => {
      // One that was asked for before must not put the old state back.
      void qc.cancelQueries({ queryKey: [...DIRECTORY, person, "settings"] });
      qc.setQueryData<DirectorySettings>([...DIRECTORY, person, "settings"], now);
    },
    onError: () => void qc.invalidateQueries({ queryKey: [...DIRECTORY, person, "settings"] }),
  });
}

export function useSwitchDirectory() {
  const person = usePerson();
  const qc = useQueryClient();
  const readAnew = useReadDirectoryAnew();
  const change = useSettingsChange((enabled: boolean) =>
    api.put<DirectorySettings>("/directory/settings", { enabled }),
  );
  return {
    ...change,
    mutateAsync: async (enabled: boolean) => {
      await change.mutateAsync(enabled);
      void qc.invalidateQueries({ queryKey: [...DIRECTORY, person, "on"] });
      void readAnew();
    },
  };
}

/** Reads from Microsoft now, or takes over what has `found` so many people. */
export const useReadMicrosoft = () =>
  useSettingsChange((found: number | null) =>
    found === null
      ? api.post<DirectorySettings>("/directory/read")
      : api.post<DirectorySettings>("/directory/accept", { found }),
  );

export type EntryChange =
  | { add: TypedEntry }
  | { id: string; change: Partial<TypedEntry> | { hidden: boolean } }
  | { remove: string };

/** Changes one entry. Hiding means the whole person, who may have others: so both lists are
 *  read anew, and it ends once they are. One comes after the other, none is dropped.
 *  `onDone`: once the server has it. */
export function useChangeEntry(onDone?: () => void) {
  const qc = useQueryClient();
  const readAnew = useReadDirectoryAnew();
  const mutationKey = [...DIRECTORY, "change-entry"];
  const path = (id: string) => `/directory/entries/${encodeURIComponent(id)}`;
  const change = useMutation({
    mutationKey,
    mutationFn: async (to: EntryChange) => {
      if ("add" in to) await api.post<DirectoryEntry>("/directory/entries", to.add);
      else if ("remove" in to) await api.delete<void>(path(to.remove));
      else await api.patch<DirectoryEntry>(path(to.id), to.change);
    },
    networkMode: "always",
    scope: { id: "directory-entries" },
    onSuccess: onDone,
    onSettled: readAnew,
  });
  return {
    ...change,
    /** Also one that was begun elsewhere on the page. */
    isBusy: useIsMutating({ mutationKey }) > 0,
    /** At this moment: a second click may come before the button knows of the first. */
    isOnItsWay: () => qc.isMutating({ mutationKey }) > 0,
  };
}
