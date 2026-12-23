// What saving a capa's setup may take away, for the setup dialog's warning.
import { useSystemReleases, type LostReleases } from "@/lib/data-rights-api";
import { useMcpConnections, type DiscoveredCapa } from "@/lib/hooks";

export interface SetupReleases {
  /** Still being found out: saving waits, or the warning would come too late. */
  checking: boolean;
  /** What to show above the save button; null: nothing is at stake. */
  warning: { releases: LostReleases | null; renamedTo: string | null } | null;
}

/** Whether saving the capa's setup can take releases away: it may point a
 *  server that is not a shipped capa's elsewhere, and it gives a connection
 *  renamed since its declared name back. */
export function useSetupReleases(plugin: DiscoveredCapa): SetupReleases {
  const mcp = plugin.setup?.mcp;
  const declared = typeof mcp?.name === "string" ? mcp.name : null;
  const { data: connections, isPending, isError } = useMcpConnections();
  const names = [
    ...new Set(
      (Array.isArray(connections) ? connections : [])
        .filter((one) => one.pluginName === plugin.name)
        .map((one) => one.name),
    ),
  ];
  // Only one name, and not the declared one: that connection was renamed.
  // With several, no answer of the API tells which one the setup is about.
  const renamed =
    declared !== null && names.length === 1 && names[0] !== declared ? names[0] : null;
  const {
    isFetching,
    data,
    isError: failed,
  } = useSystemReleases(
    declared === null || (isPending && !isError) ? null : (renamed ?? declared),
  );
  // An answer from an earlier opening may be out of date.
  const checking = isFetching && !failed;
  if (failed) return { checking, warning: { releases: null, renamedTo: null } };
  if (!data || (data.departments.length === 0 && data.agents.length === 0))
    return { checking, warning: null };
  if (renamed === null && !data.targetMayChange) return { checking, warning: null };
  return { checking, warning: { releases: data, renamedTo: renamed === null ? null : declared } };
}
