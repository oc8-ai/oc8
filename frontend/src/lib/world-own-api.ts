// A member's own appointments and mails (`/world/own`): of each only its headers, never
// a text of it. Every answer is for the signed-in person alone. It is kept under their
// id, only while it is on the screen, and never in the browser's storage.
import { useEffect, useRef } from "react";
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, retryUnlessRefused } from "@/lib/api";
import { connectionKeys } from "@/lib/connections";
import { refusalCode } from "@/lib/data-rights-api";
import { ANSWER, WORLD_MAP, pathWith, thingKey, usePerson } from "@/lib/world-map-api";

/** One calendar or mailbox of one of the person's logins. */
export interface OwnSource {
  id: string;
  /** What it is, by the capa's own key; `OWN_FEEDS` knows the usual ones. */
  feed: string;
  account: string;
  /** `offered`: connected before there was this, and not asked yet. */
  state: "offered" | "filling" | "live" | "paused" | "off";
  /** A short code: see `OWN_PROBLEMS`. */
  problem: string | null;
  filledTo: string | null;
}

export type OwnKind = "appointment" | "mail";

/** What a feed brings. One that is not here is shown without a word on it. */
export const OWN_FEEDS: Partial<Record<string, OwnKind>> = {
  calendar: "appointment",
  mail: "mail",
};

/** What helps: to connect the account again, or only to wait as oc8 goes on trying.
 *  A code that is not here counts as the first. */
export const OWN_PROBLEMS: Partial<Record<string, "connect" | "wait">> = {
  login_incomplete: "connect",
  login_refused: "connect",
  scope_missing: "connect",
  busy: "wait",
  no_answer: "wait",
  not_enabled: "wait",
  unreachable: "wait",
};

export interface OwnPerson {
  name: string | null;
  mail: string | null;
  role: "from" | "to" | "with";
}

export interface OwnEntry {
  id: string;
  kind: OwnKind;
  title: string;
  /** Of an all-day appointment midnight UTC of its first day and of the day after its
   *  last: days, not moments, wherever the person is. */
  startsAt: string;
  endsAt: string | null;
  allDay: boolean;
  place: string | null;
  /** Of a mail: the person sent it. */
  outgoing: boolean;
  url: string | null;
  account: string;
  people: OwnPerson[];
  /** Records of the overview that have to do with somebody who takes part. */
  things: { refId: string; name: string; kind: string }[];
}

/** The latest first. */
interface OwnPage {
  entries: OwnEntry[];
  cursor: string | null;
}

interface Asked {
  ref?: string;
  kind?: OwnKind;
  /** With the offset of the person's clock: all-day ones go by the day there. */
  since?: string;
  until?: string;
  cursor?: string | null;
  limit?: number;
}

const readEntries = (asked: Asked) =>
  api.get<OwnPage>(pathWith("/world/own/entries", { ...asked }));

const FULL_PAGE = 50;
/** Only so that a cursor that leads nowhere cannot go on for ever. */
const MOST_PAGES = 20;
const MAILS_AT_ONCE = 10;

/** Everything there is: the latest come first, and it is the next that matter. */
async function readAll(asked: Asked): Promise<OwnEntry[]> {
  const found = new Map<string, OwnEntry>();
  let cursor: string | null = null;
  for (let n = 0; n < MOST_PAGES; n++) {
    const page: OwnPage = await readEntries({ ...asked, cursor, limit: FULL_PAGE });
    for (const one of page.entries) found.set(one.id, one);
    cursor = page.cursor;
    if (cursor === null) break;
  }
  return [...found.values()];
}

// Under the connections: a login that is added or removed changes these too.
const sourcesKey = (person: string | null) => [...connectionKeys.all, "own", person] as const;
const ownKey = (person: string | null) => [...WORLD_MAP, person, "own"] as const;

const isRead = ({ state }: OwnSource) => state !== "offered" && state !== "off";

export function useOwnSources() {
  const person = usePerson();
  const qc = useQueryClient();
  const query = useQuery({
    queryKey: sourcesKey(person),
    queryFn: () => api.get<OwnSource[]>("/world/own/sources"),
    enabled: person !== null,
    gcTime: 0,
    retry: retryUnlessRefused,
    refetchInterval: ({ state: { data } }) =>
      data?.some((one) => one.state === "filling")
        ? 5_000
        : data?.some((one) => one.state === "live")
          ? 60_000
          : false,
  });
  // The menu and the entries go by them: also when a login was removed elsewhere on
  // the page, or a first reading has ended.
  const { data } = query;
  const now = data
    ?.filter(isRead)
    .map((one) => `${one.id} ${one.account} ${one.state === "filling"}`)
    .sort()
    .join("\n");
  const before = useRef<{ person: string | null; now: string } | null>(null);
  useEffect(() => {
    if (now === undefined) return;
    const was = before.current;
    before.current = { person, now };
    if (!was || was.person !== person || was.now === now) return;
    void qc.invalidateQueries({ queryKey: [...WORLD_MAP, person, "state"] });
    void qc.invalidateQueries({ queryKey: ownKey(person) });
  }, [now, person, qc]);
  return query;
}

/** Switches sources on or off. Off, what was stored of them is deleted. */
export function useSwitchOwn() {
  const person = usePerson();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ ids, on }: { ids: string[]; on: boolean }) => {
      const done = await Promise.allSettled(
        ids.map((id) =>
          api.post<unknown>(`/world/own/sources/${encodeURIComponent(id)}/${on ? "on" : "off"}`),
        ),
      );
      const failed = done.find((one) => one.status === "rejected");
      if (failed) throw failed.reason;
    },
    // Offline it fails at once: nobody expects it to happen later.
    networkMode: "always",
    onSettled: () => {
      void qc.invalidateQueries({ queryKey: [...WORLD_MAP, person, "state"] });
      void qc.invalidateQueries({ queryKey: ownKey(person) });
      return qc.invalidateQueries({ queryKey: sourcesKey(person) });
    },
  });
}

/** The appointments between two moments, whole. `day` names the time asked for. */
export function useOwnAppointments(day: string, since: string, until: string, enabled: boolean) {
  const person = usePerson();
  return useQuery({
    ...ANSWER,
    queryKey: [...ownKey(person), "appointments", day],
    queryFn: () => readAll({ kind: "appointment", since, until }),
    enabled: enabled && person !== null,
  });
}

/** The appointments with somebody of a thing that are not over yet. */
export function useOwnAhead(refId: string, now: () => string) {
  const person = usePerson();
  return useQuery({
    ...ANSWER,
    // Under the thing: they are read anew with it.
    queryKey: [...thingKey(person, refId), "own", "ahead"],
    queryFn: () => readAll({ ref: refId, kind: "appointment", since: now() }),
    enabled: person !== null,
  });
}

/** A list page by page. A cursor counts only for the question it was given for, so the
 *  time asked for goes with it. */
function useOwnPages(queryKey: readonly unknown[], asked: Asked, until?: () => string, on = true) {
  const qc = useQueryClient();
  const query = useInfiniteQuery({
    ...ANSWER,
    queryKey,
    queryFn: async ({ pageParam }) => {
      const before = pageParam?.until ?? until?.();
      const page = await readEntries({
        ...asked,
        until: before,
        cursor: pageParam?.cursor,
        limit: MAILS_AT_ONCE,
      });
      return { ...page, until: before };
    },
    initialPageParam: null as { cursor: string; until: string | undefined } | null,
    getNextPageParam: ({ cursor, until: before }) =>
      cursor === null ? null : { cursor, until: before },
    enabled: on,
  });
  const { error } = query;
  const key = JSON.stringify(queryKey);
  useEffect(() => {
    if (refusalCode(error) !== "bad_cursor") return;
    void qc.resetQueries({ queryKey: JSON.parse(key) as unknown[], exact: true });
  }, [error, qc, key]);
  const entries = query.data?.pages.flatMap((page) => page.entries);
  return {
    ...query,
    entries: entries && [...new Map(entries.map((one) => [one.id, one])).values()],
  };
}

export function useOwnMails(enabled: boolean) {
  const person = usePerson();
  return useOwnPages(
    [...ownKey(person), "mails"],
    { kind: "mail" },
    undefined,
    enabled && person !== null,
  );
}

/** The mails and the appointments that began before now, with somebody of a thing. */
export function useOwnBefore(refId: string, now: () => string) {
  const person = usePerson();
  return useOwnPages(
    [...thingKey(person, refId), "own", "before"],
    { ref: refId },
    now,
    person !== null,
  );
}

/** What the sources bring, as far as it is known: null while it is not. */
export function kindsRead(sources: OwnSource[] | undefined): Set<OwnKind> | null {
  const read = sources?.filter(isRead);
  if (!read?.length) return null;
  const kinds = read.map(({ feed }) => OWN_FEEDS[feed]);
  return kinds.includes(undefined) ? null : new Set(kinds as OwnKind[]);
}
