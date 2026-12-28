// The company overview as one person sees it (`/world`, without its switches:
// those are in `world-api.ts`). Every answer is that person's own. It is kept
// under their id, only while it is on the screen, and asked for again on the
// next visit rather than on a timer: a question may go to the systems
// themselves, and a person has three at a time.
import { useEffect, useSyncExternalStore } from "react";
import {
  useInfiniteQuery,
  useIsMutating,
  useMutation,
  useQuery,
  useQueryClient,
  type InfiniteData,
} from "@tanstack/react-query";

import { ApiError, api, retryUnlessRefused } from "@/lib/api";
import { refusalCode, type Named } from "@/lib/data-rights-api";
import { useMay } from "@/lib/governance-hooks";
import { useAuth } from "@/lib/hooks";
import type { WorldProblem } from "@/lib/world-api";
import type { OwnKind } from "@/lib/world-own-api";

type Translations = Record<string, string>;

export interface WorldState {
  /** Off also where there is only what the person may not see. */
  on: boolean;
  mayCorrect: boolean;
  /** They have appointments or mails of their own here, seen by nobody else. */
  own: boolean;
  /** The kinds they may see, not those there are any of. */
  kinds: string[];
  /** Those of them whose records are open or closed. */
  openKinds: string[];
  /** "Who's who" is switched on, and they may see it. */
  directory: boolean;
}

export interface WorldCard {
  /** The address of the thing the record is of. */
  refId: string;
  system: string;
  /** Its id in the system. */
  record: string;
  url: string | null;
  kind: string;
  name: string;
  status: string | null;
  statusLabel: string | null;
  statusLabelTranslations: Translations;
  isOpen: boolean | null;
  archived: boolean;
  /** A day, without a time. */
  dueOn: string | null;
  changedAt: string;
}

export interface WorldFact {
  key: string;
  label: string;
  labelTranslations: Translations;
  /** `date`: `value` is a day, or a time in UTC. */
  type: "text" | "date" | "money" | "number";
  value: unknown;
  /** null: show `value`. */
  valueLabel: string | null;
  valueLabelTranslations: Translations;
  currency: string | null;
}

export interface WorldRecord extends WorldCard {
  facts: WorldFact[];
  createdAt: string | null;
}

export interface WorldLink {
  kind: "works_at" | "part_of" | "belongs_to" | "concerns";
  /** The thing names the record; else the record names the thing. */
  outward: boolean;
  record: WorldCard;
}

export interface WorldLine {
  record: WorldCard;
  what: string;
  at: string;
  byAgent: boolean;
  agent: string | null;
  person: string | null;
  reason: string | null;
  /** null: what came of it is not known, and is left out. */
  outcome: string | null;
  field: string | null;
  fieldLabel: string | null;
  fieldLabelTranslations: Translations;
  /** Without a label: show the value. */
  old: unknown;
  oldLabel: string | null;
  oldLabelTranslations: Translations;
  new: unknown;
  newLabel: string | null;
  newLabelTranslations: Translations;
}

export interface WorldSuggestion {
  /** On a thing: a record of it. `b` is the other. */
  a: WorldCard;
  b: WorldCard;
  reason: "vat" | "mail" | "domain" | "person";
}

export type WorldVerdict = "same" | "different";

/** What every answer says about itself. */
interface Told {
  /** Systems that did not answer: something may be missing. */
  silent: string[];
  /** The person's own login decided what is here; not all may be shown. */
  byOwnLogin: boolean;
}

export interface WorldWaiting {
  approvalId: string;
  agentId: string;
  agentName: string;
  asks: "read" | "change";
  tool: string;
  system: string;
  since: string;
}

/** Of a person or an agent, at one record of a thing. */
export interface WorldNote {
  id: string;
  refId: string;
  text: string;
  at: string;
  byAgent: boolean;
  /** Who wrote it, where that is still known and may be told. */
  person: string | null;
  agent: string | null;
  mine: boolean;
  mayDelete: boolean;
  /** Its author shared it out of an appointment, a mail or a chat of their own. */
  sharedFrom: OwnKind | null;
}

/** What the person shared, as they see it themselves. */
export interface SharedByMe {
  id: string;
  text: string;
  sharedFrom: OwnKind;
  createdAt: string;
  /** null: it cannot be shown to them now, hidden, gone or its system silent. */
  thing: WorldCard | null;
}

/** In characters, not in halves of them (`length`). */
export const LONGEST_NOTE = 1000;
/** A thing comes with so many, as on the server (`MOST_NOTES`). */
const MOST_NOTES = 20;

export interface WorldThing extends Told {
  refId: string;
  kind: string;
  name: string;
  roles: string[];
  records: WorldRecord[];
  links: WorldLink[];
  /** Kinds with more than `links` has. One without a cursor has more only in
   *  its system. */
  moreOf: string[];
  linkCursors: Record<string, string>;
  history: WorldLine[];
  moreHistory: boolean;
  historyCursor: string | null;
  open: WorldCard[];
  moreOpen: boolean;
  /** What waits for a yes: only that it does. The rest is on the approval's page. */
  waiting: WorldWaiting[];
  moreWaiting: boolean;
  /** The newest. */
  notes: WorldNote[];
  moreNotes: boolean;
  corrections: { refId: string; other: WorldCard; verdict: WorldVerdict }[];
  suggestions: WorldSuggestion[];
}

export interface WorldHit {
  record: WorldCard;
  systems: string[];
}

export interface WorldFound extends Told {
  hits: WorldHit[];
  more: boolean;
}

/** A page. The end is where there is no `cursor`, not a short or empty one.
 *  `more` at the end: only the systems have the rest. */
export interface WorldListed extends WorldFound {
  cursor: string | null;
}

export interface WorldLinks extends Told {
  links: WorldLink[];
  cursor: string | null;
  more: boolean;
}

export interface WorldHistory extends Told {
  lines: WorldLine[];
  cursor: string | null;
}

export interface WorldQueries extends Told {
  queries: { key: string; label: string; labelTranslations: Translations; kind: string }[];
}

export interface WorldAnswer extends Told {
  system: string;
  kind: string;
  /** `label` is the field's own name where the capa has no word for it. */
  columns: Pick<WorldFact, "key" | "label" | "labelTranslations" | "type">[];
  rows: {
    /** Its id in the system. */
    record: string;
    url: string | null;
    /** One for each column, in their order. */
    cells: Pick<WorldFact, "value" | "valueLabel" | "valueLabelTranslations" | "currency">[];
  }[];
  more: boolean;
  capped: boolean;
  /** Set: `rows` says nothing. */
  problem: WorldProblem | null;
}

export interface WorldReaders {
  records: {
    record: WorldCard;
    departments: Named[];
    agents: { id: string; name: string; departments: Named[]; outside: boolean }[];
  }[];
  also: "own_logins";
}

/** Everything read from the map, whoever read it. */
export const WORLD_MAP = ["world-map"] as const;

export function usePerson(): string | null {
  const { data } = useAuth();
  return data ? (data.memberId ?? data.subject) : null;
}

const isBusy = (error: unknown): error is ApiError =>
  error instanceof ApiError && error.status === 429;

const MOST_WAITS = 5;

/** How every answer about the overview is kept. */
export const ANSWER = {
  gcTime: 0,
  staleTime: Number.POSITIVE_INFINITY,
  refetchOnWindowFocus: false,
  refetchOnReconnect: false,
  // Too many questions at once passes by itself, unlike every other refusal.
  retry: (failures: number, error: unknown) =>
    isBusy(error) ? failures < MOST_WAITS : retryUnlessRefused(failures, error),
  retryDelay: (failures: number, error: unknown) =>
    isBusy(error)
      ? Math.max(error.retryAfter ?? 2, 1) * 1000
      : Math.min(1000 * 2 ** failures, 30_000),
} as const;

/** The question waits because there are too many, and goes on by itself. */
export function isWaiting(query: { isFetching: boolean; failureReason: unknown }): boolean {
  // Both read every time: a query only tells of changes to what was read of it.
  const { isFetching, failureReason } = query;
  return isFetching && isBusy(failureReason);
}

/** There is no connection: the question is asked once it is back. */
export const isOffline = (query: { fetchStatus: string }) => query.fetchStatus === "paused";

/** The things of all pages; one that changed meanwhile may be on two. */
export function hitsOf(data: InfiniteData<WorldListed, unknown> | undefined): WorldHit[] {
  const hits = data?.pages.flatMap((page) => page.hits) ?? [];
  return [...new Map(hits.map((hit) => [hit.record.refId, hit])).values()];
}

export function pathWith(path: string, params: Record<string, string | number | null | undefined>) {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== null && value !== undefined) query.set(key, String(value));
  }
  return query.size > 0 ? `${path}?${query}` : path;
}

const thingPath = (refId: string) => `/world/things/${encodeURIComponent(refId)}`;

/** Whether the person has the overview, and what of it. The menu asks, so it is
 *  kept over every change of page. Not for long while it is off: somebody may
 *  just be switching it on. */
export function useWorldState() {
  const person = usePerson();
  const may = useMay()("world:view");
  return useQuery({
    queryKey: [...WORLD_MAP, person, "state"],
    queryFn: () => api.get<WorldState>("/world/state"),
    // What is their own needs no right; of the map they are told nothing without it.
    select: (state) =>
      may ? state : { ...state, on: false, mayCorrect: false, kinds: [], directory: false },
    enabled: person !== null,
    gcTime: 0,
    staleTime: (query) => (query.state.data?.on ? 5 * 60_000 : 30_000),
    retry: retryUnlessRefused,
  });
}

/** The things of a kind, the last changed first. `kind` null asks nothing. */
export function useWorldThings(kind: string | null, onlyOpen: boolean) {
  const person = usePerson();
  const qc = useQueryClient();
  const query = useInfiniteQuery({
    ...ANSWER,
    queryKey: [...WORLD_MAP, person, "things", kind, onlyOpen],
    queryFn: ({ pageParam }) =>
      api.get<WorldListed>(
        pathWith("/world/things", { kind, open: onlyOpen ? "true" : null, cursor: pageParam }),
      ),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.cursor,
    enabled: person !== null && kind !== null,
  });
  const { error } = query;
  useEffect(() => {
    if (refusalCode(error) !== "bad_cursor") return;
    void qc.resetQueries({ queryKey: [...WORLD_MAP, person, "things", kind, onlyOpen] });
  }, [error, qc, person, kind, onlyOpen]);
  return query;
}

/** The best fits first. An empty `word` asks nothing. */
export function useWorldSearch(
  word: string,
  {
    kind,
    onlyOpen = false,
    limit = 50,
  }: { kind?: string; onlyOpen?: boolean; limit?: number } = {},
) {
  const person = usePerson();
  return useQuery({
    ...ANSWER,
    queryKey: [...WORLD_MAP, person, "search", word, kind ?? null, onlyOpen, limit],
    queryFn: () =>
      api.get<WorldFound>(
        pathWith("/world/search", { q: word, kinds: kind, open: onlyOpen ? "true" : null, limit }),
      ),
    enabled: person !== null && word !== "",
  });
}

export const thingKey = (person: string | null, refId: string) =>
  [...WORLD_MAP, person, "thing", refId] as const;

export function useWorldThing(refId: string) {
  const person = usePerson();
  return useQuery({
    ...ANSWER,
    queryKey: thingKey(person, refId),
    queryFn: () => api.get<WorldThing>(thingPath(refId)),
    enabled: person !== null,
  });
}

/** The thing gives the cursors, so one that is not taken needs a new thing. */
function useNewCursors(error: unknown, person: string | null, refId: string) {
  const qc = useQueryClient();
  useEffect(() => {
    if (refusalCode(error) !== "bad_cursor") return;
    void qc.invalidateQueries({ queryKey: thingKey(person, refId), exact: true });
  }, [error, qc, person, refId]);
}

/** The links of a kind after those the thing came with (`linkCursors`). */
export function useWorldLinks(refId: string, kind: string, after: string, enabled: boolean) {
  const person = usePerson();
  const query = useInfiniteQuery({
    ...ANSWER,
    queryKey: [...thingKey(person, refId), "links", kind, after],
    queryFn: ({ pageParam }) =>
      api.get<WorldLinks>(pathWith(`${thingPath(refId)}/links`, { kind, cursor: pageParam })),
    initialPageParam: after,
    getNextPageParam: (last) => last.cursor,
    enabled: enabled && person !== null,
  });
  useNewCursors(query.error, person, refId);
  return query;
}

/** The history before what the thing came with (`historyCursor`). */
export function useWorldHistory(refId: string, after: string, enabled: boolean) {
  const person = usePerson();
  const query = useInfiniteQuery({
    ...ANSWER,
    queryKey: [...thingKey(person, refId), "history", after],
    queryFn: ({ pageParam }) =>
      api.get<WorldHistory>(pathWith(`${thingPath(refId)}/history`, { cursor: pageParam })),
    initialPageParam: after,
    getNextPageParam: (last) => last.cursor,
    enabled: enabled && person !== null,
  });
  useNewCursors(query.error, person, refId);
  return query;
}

/** Reads the thing and all that belongs to it anew. */
export function useRefreshThing(refId: string) {
  const person = usePerson();
  const qc = useQueryClient();
  return () => qc.invalidateQueries({ queryKey: thingKey(person, refId) });
}

/** What became of the notes is put into the thing as it is on the screen: to
 *  read it anew would ask the systems again and take the live answers away.
 *  By now that may be the same thing, opened at another of its records. */
function useNotesOf(refId: string) {
  const person = usePerson();
  const qc = useQueryClient();
  return (change: (thing: WorldThing) => Partial<WorldThing>) => {
    const things = qc.getQueryCache().findAll({
      queryKey: [...WORLD_MAP, person, "thing"],
      predicate: ({ queryKey }) => queryKey.length === thingKey(person, refId).length,
    });
    for (const { queryKey, state } of things) {
      const thing = state.data as WorldThing | undefined;
      if (thing) {
        if (!thing.records.some((record) => record.refId === refId)) continue;
        qc.setQueryData<WorldThing>(queryKey, { ...thing, ...change(thing) });
      }
      // One being read right now may still be without it. The first reading of
      // a thing is only given up by a reset.
      if (state.fetchStatus === "idle") continue;
      if (thing) void qc.invalidateQueries({ queryKey, exact: true });
      else void qc.resetQueries({ queryKey, exact: true });
    }
  };
}

/** Nobody knows whether it was done: no answer came, or one that says nothing. */
export const isUnclear = (error: unknown) => !(error instanceof ApiError) || error.status >= 500;

/** Writes a note at the record `refId`. `sharedFrom`: the kind of the person's own entry it
 *  is shared out of. Which one it is, is not told: neither the server nor a key here. */
export function useWriteNote(refId: string, sharedFrom?: OwnKind) {
  const person = usePerson();
  const qc = useQueryClient();
  const change = useNotesOf(refId);
  const mutationKey = [...thingKey(person, refId), sharedFrom ? "share" : "write-note"];
  const write = useMutation({
    mutationKey,
    mutationFn: (text: string) =>
      api.post<WorldNote>(
        `${thingPath(refId)}/notes`,
        sharedFrom ? { text, sharedFrom } : { text },
      ),
    // Offline it fails at once: nobody expects it to happen later.
    networkMode: "always",
    onSettled: () => {
      if (sharedFrom) void qc.invalidateQueries({ queryKey: sharedKey(person) });
    },
    onError: (error) => {
      // It may be there: the page is to say so.
      if (sharedFrom && isUnclear(error)) {
        void qc.invalidateQueries({ queryKey: thingKey(person, refId), exact: true });
      }
    },
    onSuccess: (note) =>
      change(({ notes, moreNotes }) => {
        const all = [note, ...notes.filter((one) => one.id !== note.id)];
        return {
          notes: all.slice(0, MOST_NOTES),
          moreNotes: moreNotes || all.length > MOST_NOTES,
        };
      }),
  });
  return {
    ...write,
    /** Also one sent before the page was left and opened again. */
    isSaving: useIsMutating({ mutationKey }) > 0,
    /** The same at this moment: a click may come before the button knows. */
    isOnItsWay: () => qc.isMutating({ mutationKey }) > 0,
  };
}

/** The text of a note not saved yet: kept while the app is open, for this
 *  person and record only, and gone with everything else of theirs. Never in
 *  the browser's storage, where the next person would find it. */
export function useNoteDraft(refId: string) {
  const person = usePerson();
  const qc = useQueryClient();
  const queryKey = [...WORLD_MAP, person, "note-draft", refId];
  // Not `useQuery`: it tells a moment later, and the cursor would jump.
  const text = useSyncExternalStore(
    (onChange) => qc.getQueryCache().subscribe(onChange),
    () => qc.getQueryData<string>(queryKey) ?? "",
    () => "",
  );
  const setText = (change: (now: string) => string) => {
    qc.setQueryDefaults(queryKey, { gcTime: Number.POSITIVE_INFINITY });
    qc.setQueryData<string>(queryKey, (now) => change(now ?? ""));
  };
  return [text, setText] as const;
}

export function useDeleteNote(refId: string) {
  const person = usePerson();
  const qc = useQueryClient();
  const change = useNotesOf(refId);
  return useMutation({
    mutationFn: (id: string) => api.delete<void>(`/world/notes/${encodeURIComponent(id)}`),
    // Offline it fails at once: nobody expects it to happen later.
    networkMode: "always",
    onSuccess: (_nothing, id) => {
      const thing = qc.getQueryData<WorldThing>(thingKey(person, refId));
      change(({ notes }) => ({ notes: notes.filter((one) => one.id !== id) }));
      // Only the server has the next older one.
      if (thing?.moreNotes) {
        void qc.invalidateQueries({ queryKey: thingKey(person, refId), exact: true });
      }
    },
  });
}

const sharedKey = (person: string | null) => [...WORLD_MAP, person, "shared-by-me"] as const;

/** All they have shared, the newest first. */
export function useSharedByMe() {
  const person = usePerson();
  return useInfiniteQuery({
    ...ANSWER,
    queryKey: sharedKey(person),
    queryFn: ({ pageParam }) =>
      api.get<{ notes: SharedByMe[]; cursor: string | null }>(
        pathWith("/world/notes/mine", { cursor: pageParam }),
        { cache: "no-store" },
      ),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.cursor,
    enabled: person !== null,
  });
}

export function useTakeBack() {
  const person = usePerson();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (id: string) => {
      try {
        await api.delete<void>(`/world/notes/${encodeURIComponent(id)}`);
      } catch (error) {
        // It is gone, as was asked.
        if (!(error instanceof ApiError && error.status === 404)) throw error;
      }
    },
    // Offline it fails at once: nobody expects it to happen later.
    networkMode: "always",
    // Also after a failure: it may be gone.
    onSettled: () => qc.invalidateQueries({ queryKey: sharedKey(person) }),
  });
}

/** The questions the systems answer live about a thing. */
export function useWorldQueries(refId: string) {
  const person = usePerson();
  return useQuery({
    ...ANSWER,
    queryKey: [...thingKey(person, refId), "queries"],
    queryFn: () => api.get<WorldQueries>(`${thingPath(refId)}/queries`),
    enabled: person !== null,
  });
}

/** Asks one of them, by its key. A mutation: every answer is asked for. */
export function useAskWorldQuery(refId: string) {
  return useMutation({
    mutationFn: (key: string) =>
      api.post<WorldAnswer>(`${thingPath(refId)}/queries/${encodeURIComponent(key)}`),
    gcTime: 0,
    // Offline it fails at once instead of being asked at some later time.
    networkMode: "always",
  });
}

/** Whom releases show the thing to. Only for who manages them: `enabled`. */
export function useWorldReaders(refId: string, enabled: boolean) {
  const person = usePerson();
  return useQuery({
    ...ANSWER,
    queryKey: [...thingKey(person, refId), "readers"],
    queryFn: () => api.get<WorldReaders>(`${thingPath(refId)}/readers`),
    enabled: enabled && person !== null,
  });
}

/** Two records are the same thing, or are not. Afterwards the thing at an
 *  address may be made of other records, so everything is read anew. */
export function useCorrectWorld() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (pair: { a: string; b: string; verdict: WorldVerdict }) =>
      api.post<void>("/world/corrections", pair),
    // Offline it fails at once: nobody expects it to happen later.
    networkMode: "always",
    // Not waited for: reading anew may take longer than saying that it worked.
    onSettled: () => void qc.invalidateQueries({ queryKey: WORLD_MAP }),
  });
}

export function useWithdrawCorrection() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ a, b }: { a: string; b: string }) =>
      api.delete<void>(pathWith("/world/corrections", { a, b })),
    // Offline it fails at once: nobody expects it to happen later.
    networkMode: "always",
    // Not waited for: reading anew may take longer than saying that it worked.
    onSettled: () => void qc.invalidateQueries({ queryKey: WORLD_MAP }),
  });
}
