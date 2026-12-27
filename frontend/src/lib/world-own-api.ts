// A member's own appointments and mails (`/world/own`): of each only its headers, never
// a text of it. Every answer is for the signed-in person alone. It is kept under their
// id, only while it is on the screen, and neither in the browser's storage nor in its
// cache on the disk.
import { useEffect, useRef } from "react";
import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
  type QueryClient,
} from "@tanstack/react-query";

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
  /** Its login, as Connections knows it, and what that is a login to. */
  connectionId: string | null;
  integration: string | null;
  /** When a pass over it last ended well: what is read of it may be other since. */
  readAt: string | null;
}

export type OwnKind = "appointment" | "mail";

/** What a feed brings. One that is not here is shown without a word on it. */
export const OWN_FEEDS: Partial<Record<string, OwnKind>> = {
  calendar: "appointment",
  mail: "mail",
};

/** What helps: to connect the account again, to agree to more while doing so, only to
 *  wait, as oc8 goes on trying, or nothing, as the account has no such thing. */
export type OwnHelp = "connect" | "agree" | "wait" | "none";

export const OWN_PROBLEMS: Partial<Record<string, OwnHelp>> = {
  login_refused: "connect",
  scope_missing: "agree",
  not_reachable: "wait",
  failed: "wait",
  no_mailbox: "none",
};

/** null: there is no problem. Of a code that is not in the table the state says enough:
 *  one that is paused is not tried again by itself. */
export const helpFor = ({ problem, state }: Pick<OwnSource, "problem" | "state">) =>
  problem === null ? null : (OWN_PROBLEMS[problem] ?? (state === "paused" ? "connect" : "wait"));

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
  /** By when they begin; without it the latest first. */
  order?: "asc";
  limit?: number;
}

const read = <T>(path: string) => api.get<T>(path, { cache: "no-store" });

const AT_ONCE = 10;
/** A week seldom has more. */
const WEEK_AT_ONCE = 50;

// Under the connections: a login that is added or removed changes these too.
const sourcesKey = (person: string | null) => [...connectionKeys.all, "own", person] as const;
const ownKey = (person: string | null) => [...WORLD_MAP, person, "own"] as const;

/** Its entries are kept. */
export const isRead = ({ state }: OwnSource) => state !== "offered" && state !== "off";

/** The entries, also those at a thing, whose page has them under the thing. */
function readAnew(qc: QueryClient, person: string | null) {
  void qc.invalidateQueries({ queryKey: ownKey(person) });
  void qc.invalidateQueries({
    queryKey: [...WORLD_MAP, person, "thing"],
    predicate: ({ queryKey }) => queryKey[thingKey(person, "").length] === "own",
  });
}

export function useReadOwnAnew() {
  const person = usePerson();
  const qc = useQueryClient();
  return () => readAnew(qc, person);
}

/** The sources, and how often what is read of them has changed since they were first
 *  asked for: only entries asked for after the last change say how it is now. */
interface Known {
  sources: OwnSource[];
  turn: number;
  /** The last turn that was more than one more pass over the same sources. An empty list
   *  from before it says nothing; one from after it stands until it is read anew. */
  doubt: number;
}

/** All of a source counts, whatever the server tells of it: its state, its problem, when
 *  it was read. */
const standOf = (sources: OwnSource[]) =>
  JSON.stringify(sources.filter(isRead).sort((a, b) => (a.id < b.id ? -1 : 1)));

const butWhen = (sources: OwnSource[]) => sources.map((one) => ({ ...one, readAt: null }));

const knownOf = (qc: QueryClient, person: string | null) =>
  qc.getQueryData<Known>(sourcesKey(person));

const sourcesQuery = (qc: QueryClient, person: string | null) => ({
  queryKey: sourcesKey(person),
  queryFn: async (): Promise<Known> => {
    const sources = await read<OwnSource[]>("/world/own/sources");
    const was = knownOf(qc, person);
    if (!was) return { sources, turn: 0, doubt: 0 };
    const turn = was.turn + Number(standOf(was.sources) !== standOf(sources));
    const isOther = standOf(butWhen(was.sources)) !== standOf(butWhen(sources));
    return { sources, turn, doubt: isOther ? turn : was.doubt };
  },
  gcTime: 0,
  retry: retryUnlessRefused,
});

export function useOwnSources() {
  const person = usePerson();
  const qc = useQueryClient();
  const query = useQuery({
    ...sourcesQuery(qc, person),
    select: ({ sources }) => sources,
    enabled: person !== null,
    refetchInterval: ({ state: { data } }) =>
      data?.sources.some((one) => one.state === "filling")
        ? 5_000
        : data?.sources.some((one) => one.state === "live")
          ? 60_000
          : false,
  });
  // The menu goes by them: also when a login was removed elsewhere on the page.
  const { data } = query;
  const now = data
    ?.filter(isRead)
    .map((one) => one.id)
    .sort()
    .join("\n");
  const before = useRef<{ person: string | null; now: string } | null>(null);
  useEffect(() => {
    if (now === undefined) return;
    const was = before.current;
    before.current = { person, now };
    if (!was || was.person !== person || was.now === now) return;
    void qc.invalidateQueries({ queryKey: [...WORLD_MAP, person, "state"] });
  }, [now, person, qc]);
  return query;
}

/** Switches sources on or off. Off, what was stored of them is deleted. */
export function useSwitchOwn() {
  const person = usePerson();
  const qc = useQueryClient();
  const mutationKey = [...ownKey(person), "switch"];
  const change = useMutation({
    mutationKey,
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
      readAnew(qc, person);
      return qc.invalidateQueries({ queryKey: sourcesKey(person) });
    },
  });
  return {
    ...change,
    /** At this moment: a second click may come before the button knows of the first. */
    isOnItsWay: () => qc.isMutating({ mutationKey }) > 0,
  };
}

interface ReadPage extends OwnPage {
  asked: Asked;
  /** Of the sources, when it was asked for. */
  turn: number;
}

/** A list page by page. A cursor counts only for the question it was given for, so what
 *  was asked goes with it: `ask` may name the time it is now. */
function useOwnPages(queryKey: readonly unknown[], ask: () => Asked, enabled: boolean) {
  const person = usePerson();
  const qc = useQueryClient();
  const readPage = async (next: { cursor: string; asked: Asked } | null): Promise<ReadPage> => {
    const asked = next?.asked ?? { limit: AT_ONCE, ...ask() };
    const turn = knownOf(qc, person)?.turn ?? 0;
    const page = await read<OwnPage>(
      pathWith("/world/own/entries", { ...asked, cursor: next?.cursor }),
    );
    return { ...page, asked, turn };
  };
  const query = useInfiniteQuery({
    ...ANSWER,
    queryKey,
    queryFn: ({ pageParam }) => readPage(pageParam),
    initialPageParam: null as { cursor: string; asked: Asked } | null,
    getNextPageParam: ({ cursor, asked }) => (cursor === null ? null : { cursor, asked }),
    enabled,
  });
  const { data, error, isError, refetch } = query;
  const key = JSON.stringify(queryKey);
  useEffect(() => {
    if (refusalCode(error) !== "bad_cursor") return;
    void qc.resetQueries({ queryKey: JSON.parse(key) as unknown[], exact: true });
  }, [error, qc, key]);

  // Whoever shows entries also shows how the sources stand, and so asks for them.
  const { data: known } = useQuery({ ...sourcesQuery(qc, person), enabled: false });
  const { turn, doubt } = known ?? { turn: 0, doubt: 0 };
  const readIn = data?.pages[0].turn;
  const isOld = readIn !== undefined && readIn !== turn;
  // Once for each change: one that fails is asked for again by the person.
  const tried = useRef(turn);
  useEffect(() => {
    if (tried.current === turn || !(isOld || (isError && readIn === undefined))) return;
    tried.current = turn;
    void refetch();
  }, [turn, readIn, isOld, isError, refetch]);

  const looking = useRef(false);
  /** Reads in the background whether something is new. Of several pages only the first is
   *  asked for; the others go when it has changed, unless `held`: then all are read. */
  const look = async (held: () => boolean) => {
    if (looking.current || query.isFetching) return;
    if (!data || data.pages.length === 1) return void refetch({ cancelRefetch: false });
    looking.current = true;
    try {
      const first = await readPage(null);
      // Read or left meanwhile.
      if (qc.getQueryData(queryKey) !== data) return;
      if (qc.isFetching({ queryKey, exact: true }) > 0) return;
      const [was, ...others] = data.pages;
      const same =
        first.cursor !== null && JSON.stringify(first.entries) === JSON.stringify(was.entries);
      if (!same && held()) return void refetch();
      qc.setQueryData<typeof data>(
        queryKey,
        same
          ? { ...data, pages: [first, ...others] }
          : { pages: [first], pageParams: data.pageParams.slice(0, 1) },
      );
    } catch {
      // It tells of the failure, or gets through.
      if (qc.getQueryData(queryKey) === data) void refetch({ cancelRefetch: false });
    } finally {
      looking.current = false;
    }
  };

  const entries = data?.pages.flatMap((page) => page.entries);
  return {
    ...query,
    look,
    /** From before the sources stood as they do now. */
    isOld: readIn !== undefined && readIn < doubt,
    entries: entries && [...new Map(entries.map((one) => [one.id, one])).values()],
  };
}

/** The appointments between two moments, the soonest first. `day` names the time asked for. */
export function useOwnAppointments(day: string, since: string, until: string) {
  const person = usePerson();
  return useOwnPages(
    [...ownKey(person), "appointments", day],
    () => ({ kind: "appointment", since, until, order: "asc", limit: WEEK_AT_ONCE }),
    person !== null,
  );
}

/** The latest first. */
export function useOwnMails() {
  const person = usePerson();
  return useOwnPages([...ownKey(person), "mails"], () => ({ kind: "mail" }), person !== null);
}

/** The appointments with somebody of a thing that are not over yet, the soonest first. */
export function useOwnAhead(refId: string, now: () => string) {
  const person = usePerson();
  return useOwnPages(
    // Under the thing: they are read anew with it.
    [...thingKey(person, refId), "own", "ahead"],
    () => ({ ref: refId, kind: "appointment", since: now(), order: "asc" }),
    person !== null,
  );
}

/** The mails and the appointments that began before now, with somebody of a thing, the
 *  latest first. */
export function useOwnBefore(refId: string, now: () => string) {
  const person = usePerson();
  return useOwnPages(
    [...thingKey(person, refId), "own", "before"],
    () => ({ ref: refId, until: now() }),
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
