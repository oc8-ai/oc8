// Sentences that got no clear answer: they may be there for others to read. It is kept until
// they were shared for sure, are seen or put away, for this person, and only while the app is open.
import { useEffect, useMemo, useSyncExternalStore } from "react";
import { useQueryClient, type QueryClient } from "@tanstack/react-query";

import { WORLD_MAP, usePerson } from "@/lib/world-map-api";

export interface MaybeShared {
  refId: string;
  /** What the entry is called. */
  name: string;
  text: string;
}

const NONE: MaybeShared[] = [];
const keyOf = (person: string | null) => [...WORLD_MAP, person, "maybe-shared"];

function change(
  qc: QueryClient,
  person: string | null,
  how: (now: MaybeShared[]) => MaybeShared[],
) {
  const queryKey = keyOf(person);
  qc.setQueryDefaults(queryKey, { gcTime: Number.POSITIVE_INFINITY });
  qc.setQueryData<MaybeShared[]>(queryKey, (now) => how(now ?? NONE));
}

export function useMaybeShared() {
  const person = usePerson();
  const qc = useQueryClient();
  const all = useSyncExternalStore(
    (onChange) => qc.getQueryCache().subscribe(onChange),
    () => qc.getQueryData<MaybeShared[]>(keyOf(person)) ?? NONE,
    () => NONE,
  );
  const without = ({ refId, text }: MaybeShared) =>
    change(qc, person, (now) => now.filter((one) => one.refId !== refId || one.text !== text));
  return {
    all,
    settle: without,
    add: (one: MaybeShared) => {
      without(one);
      change(qc, person, (now) => [...now, one]);
    },
  };
}

/** The person has these before them. Without a `refId` it is not known at which entry one
 *  stands: the same words may stand at several, so it settles nothing. */
export function useSeenShared(seen: { text: string; refId?: string }[]) {
  const person = usePerson();
  const qc = useQueryClient();
  const said = JSON.stringify(seen.map(({ text, refId }) => [text, refId ?? null]));
  const known = useMemo(() => JSON.parse(said) as [string, string | null][], [said]);
  useEffect(() => {
    const isSeen = (one: MaybeShared) =>
      known.some(([text, refId]) => text === one.text && refId === one.refId);
    const now = qc.getQueryData<MaybeShared[]>(keyOf(person));
    if (now?.some(isSeen)) change(qc, person, (all) => all.filter((one) => !isSeen(one)));
  }, [known, person, qc]);
}
