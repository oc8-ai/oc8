import { useCallback, useEffect } from "react";
import { createFileRoute, useLocation } from "@tanstack/react-router";

import { OverviewPage } from "@/components/world/overview-page";
import { overviewSearch, type OverviewSearch } from "@/components/world/overview-search";
import { shortHash } from "@/lib/flow-draft-storage";
import { usePerson } from "@/lib/world-map-api";

declare module "@tanstack/react-router" {
  interface HistoryState {
    /** Whose word is in the address: a step back can lead to an entry from
     *  before another person signed in in this tab. */
    searchedBy?: string;
    /** Another value each time a notice is opened, also at the address that is open. */
    noticeOpened?: number;
  }
}

export const Route = createFileRoute("/overview/")({
  validateSearch: overviewSearch,
  component: OverviewRoute,
});

const NOTHING: OverviewSearch = {};

function OverviewRoute() {
  const navigate = Route.useNavigate();
  const matched = Route.useSearch();
  const { pathname, search: asked, state } = useLocation();
  // On the way out the address is another page's already.
  const isHere = /^\/overview\/?$/.test(pathname);
  // Both from the address: what the route has matched comes a moment later, and
  // the word would be taken for that of whoever the entry belongs to by then.
  const search = isHere ? overviewSearch(asked) : matched;
  const { q } = search;
  const { searchedBy } = state;
  const person = usePerson();
  const me = person === null ? undefined : shortHash(person);
  const isForeign = isHere && searchedBy !== undefined && searchedBy !== me;

  // In place: a step back leaves the page, not one letter of the word.
  const change = useCallback(
    (to: (now: OverviewSearch) => OverviewSearch) =>
      void navigate({ search: to, replace: true, state: { searchedBy: me } }),
    [navigate, me],
  );
  useEffect(() => {
    if (!isHere || me === undefined || q === undefined) return;
    if (isForeign) change(() => NOTHING);
    else if (searchedBy === undefined) change((now) => now);
  }, [isHere, me, q, isForeign, searchedBy, change]);

  return <OverviewPage search={isForeign ? NOTHING : search} onChange={change} />;
}
