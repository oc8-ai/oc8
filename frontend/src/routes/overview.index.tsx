import { useCallback } from "react";
import { createFileRoute } from "@tanstack/react-router";

import { OverviewPage } from "@/components/world/overview-page";
import { overviewSearch, type OverviewSearch } from "@/components/world/overview-search";

export const Route = createFileRoute("/overview/")({
  validateSearch: overviewSearch,
  component: OverviewRoute,
});

function OverviewRoute() {
  const search = Route.useSearch();
  const navigate = Route.useNavigate();
  // In place: a step back leaves the page, not one letter of the word.
  const change = useCallback(
    (to: (now: OverviewSearch) => OverviewSearch) => void navigate({ search: to, replace: true }),
    [navigate],
  );
  return <OverviewPage search={search} onChange={change} />;
}
