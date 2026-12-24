// What saving a capa's setup may take away, for the setup dialog's warning.
import {
  useMayManageDataRights,
  useSystemReleases,
  type LostReleases,
} from "@/lib/data-rights-api";
import { useGovernance } from "@/lib/governance-hooks";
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
  const governance = useGovernance();
  const may = useMayManageDataRights();
  const connections = useMcpConnections();
  const names = [
    ...new Set(
      (Array.isArray(connections.data) ? connections.data : [])
        .filter((one) => one.pluginName === plugin.name)
        .map((one) => one.name),
    ),
  ];
  // Only one name, and not the declared one: that connection was renamed.
  // With several, no answer of the API tells which one the setup is about.
  const renamed =
    declared !== null && names.length === 1 && names[0] !== declared ? names[0] : null;
  const found = useSystemReleases(connections.data ? (renamed ?? declared) : null);

  if (declared === null || (governance.data && !may)) return { checking: false, warning: null };
  const unknown = { checking: false, warning: { releases: null, renamedTo: null } };
  // Whether there is anything to warn of takes all three, one after the other.
  for (const { data, isError } of [governance, connections]) {
    if (data === undefined) return isError ? unknown : { checking: true, warning: null };
  }
  if (found.isError) return unknown;
  // An answer from an earlier opening may be out of date.
  const checking = found.isFetching || found.data === undefined;
  const releases = found.data;
  if (!releases || (releases.departments.length === 0 && releases.agents.length === 0))
    return { checking, warning: null };
  if (renamed === null && !releases.targetMayChange) return { checking, warning: null };
  return { checking, warning: { releases, renamedTo: renamed === null ? null : declared } };
}
