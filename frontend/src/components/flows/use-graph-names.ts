// The display names the canvas shows for the department and agent ids the
// stages target.

import { useMemo } from "react";

import type { GraphNames } from "@/components/flows/flow-graph-model";
import { useAgents, useDepartments } from "@/lib/hooks";

/** Names for the ids the stages target: the tenant's departments and
 *  agents, one generous page each, as the flows page reads them. */
export function useGraphNames(): GraphNames {
  const { data: departmentsPage } = useDepartments({ pageSize: 200 });
  const { data: agentsPage } = useAgents({ pageSize: 200 });
  return useMemo(() => {
    const departments = new Map((departmentsPage?.items ?? []).map((d) => [d.id, d.name]));
    const agents = new Map((agentsPage?.items ?? []).map((a) => [a.id, a.name]));
    return {
      department: (id: string) => departments.get(id) ?? id,
      agent: (id: string) => agents.get(id) ?? id,
    };
  }, [departmentsPage, agentsPage]);
}
