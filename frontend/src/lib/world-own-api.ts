// A member's own appointments, mails and chats (`/world/own`): of each only its headers,
// never a text of it. Every answer is for the signed-in person alone. It is kept under
// their id, only while it is on the screen, and neither in the browser's storage nor in
// its cache on the disk.
import { useCallback, useEffect, useRef, useState } from "react";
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

/** One calendar, mailbox or list of chats of one of the person's logins. */
export interface OwnSource {
  id: string;
  /** What it is, by the capa's own key; `OWN_FEEDS` knows the usual ones. */
  feed: string;
  account: string;
  /** `offered`: connected before there was this, and not asked yet, or, with the problem
   *  `scope_missing`, without a permission that nobody has to give. */
  state: "offered" | "filling" | "live" | "paused" | "off";
  /** A short code: see `OWN_PROBLEMS`. */
  problem: string | null;
  /** Its login, as Connections knows it, and what that is a login to. */
  connectionId: string | null;
  integration: string | null;
  /** When a pass over it last ended well: what is read of it may be other since. */
  readAt: string | null;
}

export type OwnKind = "appointment" | "mail" | "chat";

/** What a feed brings. One that is not here is shown without a word on it. */
export const OWN_FEEDS: Partial<Record<string, OwnKind>> = {
  calendar: "appointment",
  mail: "mail",
  teams: "chat",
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
  no_service: "none",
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

/** Something of it can be here, or missing. An account without the service has nothing to
 *  miss. */
export const mayBring = (one: OwnSource) => isRead(one) && one.problem !== "no_service";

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

/** `isAwaited`: something of them is on its way, and so they are asked for more often. */
export function useOwnSources(isAwaited?: (sources: OwnSource[]) => boolean) {
  const person = usePerson();
  const qc = useQueryClient();
  const query = useQuery({
    ...sourcesQuery(qc, person),
    select: ({ sources }) => sources,
    enabled: person !== null,
    refetchInterval: ({ state: { data } }) =>
      data?.sources.some((one) => one.state === "filling") || (data && isAwaited?.(data.sources))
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

/** Switches sources on or off. Off, what was stored of them is deleted. Resolves to those
 *  that could not be switched on because their login lacks the permission. */
export function useSwitchOwn() {
  const person = usePerson();
  const qc = useQueryClient();
  const mutationKey = [...ownKey(person), "switch"];
  const change = useMutation({
    mutationKey,
    mutationFn: async ({ ids, on }: { ids: string[]; on: boolean }) => {
      const done = await Promise.allSettled(
        ids.map((id) =>
          api.post<OwnSource | undefined>(
            `/world/own/sources/${encodeURIComponent(id)}/${on ? "on" : "off"}`,
          ),
        ),
      );
      const failed = done.find((one) => one.status === "rejected");
      if (failed) throw failed.reason;
      return ids.filter((_, n) => {
        const one = done[n];
        return on && one.status === "fulfilled" && one.value?.problem === "scope_missing";
      });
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

/** Of several accounts one may be held back while another is read. The server does not say
 *  which: not one that was read this recently. */
const JUST_READ = 15 * 60_000;
/** The server begins within half a minute, and a reading seldom takes longer than that. */
const MOST_WAIT = 2 * 60_000;

/** What came of a look. */
export interface OwnLook {
  /** Those that are read now, as they were before. */
  due: Pick<OwnSource, "id" | "readAt" | "problem">[];
  /** Nothing is read: it was only just tried. */
  isHeld: boolean;
  /** It was a while ago: nobody is kept waiting any longer, and `isHeld` is no news. */
  isLate: boolean;
}

/** Some of what the look has set going has not ended yet, well or not. */
export const isToCome = ({ due }: OwnLook, sources: OwnSource[]) =>
  due.some(({ id, readAt, problem }) =>
    sources.some(
      (one) =>
        one.id === id && one.state === "live" && one.problem === problem && one.readAt === readAt,
    ),
  );

const readOnLook = ({ feed, state }: OwnSource) => OWN_FEEDS[feed] === "chat" && state === "live";

/** Has read what is read only when somebody looks: the chats. The systems forbid to be
 *  asked for them more often, and the server cannot tell who asks. So `ask` is for a
 *  person alone who opens the page or presses the button, and never belongs into a query,
 *  a timer or anything that is tried again. */
export function useLookAtOwn() {
  const person = usePerson();
  const qc = useQueryClient();
  const [last, setLast] = useState<{ person: string | null; look: OwnLook } | null>(null);
  const [asking, setAsking] = useState<string | null>(null);
  // At this moment: a second click may come before the button knows of the first.
  const onItsWay = useRef<string | null>(null);

  const ask = useCallback(async () => {
    if (person === null || onItsWay.current === person) return;
    onItsWay.current = person;
    setAsking(person);
    try {
      const known = knownOf(qc, person);
      // As they are before: a reading may have ended by the time they are asked for again.
      const asked = known ?? qc.fetchQuery(sourcesQuery(qc, person)).catch(() => undefined);
      const { reading } = await api.post<{ reading: boolean }>("/world/own/look");
      const before = (await asked)?.sources.filter(readOnLook) ?? [];
      if (known) await qc.refetchQueries({ queryKey: sourcesKey(person), type: "active" });
      const older = before.filter(
        ({ readAt }) => readAt === null || Date.now() - Date.parse(readAt) >= JUST_READ,
      );
      setLast({ person, look: { due: reading ? older : [], isHeld: !reading, isLate: false } });
    } finally {
      if (onItsWay.current === person) onItsWay.current = null;
      setAsking((now) => (now === person ? null : now));
    }
  }, [person, qc]);

  useEffect(() => {
    if (!last || last.look.isLate) return;
    const late = { ...last, look: { ...last.look, isLate: true } };
    const timer = window.setTimeout(() => setLast(late), MOST_WAIT);
    return () => window.clearTimeout(timer);
  }, [last]);

  return {
    ask,
    isAsking: asking !== null && asking === person,
    look: last !== null && last.person === person ? last.look : null,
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

/** By their last message, the latest first. */
export function useOwnChats() {
  const person = usePerson();
  return useOwnPages([...ownKey(person), "chats"], () => ({ kind: "chat" }), person !== null);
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

/** The mails, the chats and the appointments that began before now, with somebody of a
 *  thing, the latest first. */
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
  const read = sources?.filter(mayBring);
  if (!read?.length) return null;
  const kinds = read.map(({ feed }) => OWN_FEEDS[feed]);
  return kinds.includes(undefined) ? null : new Set(kinds as OwnKind[]);
}

/** The chats among the sources. Unlike the other kinds they are only spoken of where they
 *  are known to be: most accounts have none. */
export const chatsAmong = (sources: OwnSource[] | undefined) =>
  (sources ?? []).filter((one) => mayBring(one) && OWN_FEEDS[one.feed] === "chat");
