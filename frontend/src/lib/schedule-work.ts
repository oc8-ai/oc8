import { useMutation, useMutationState, useQueryClient } from "@tanstack/react-query";

const KEY = "schedule-work";

interface Work {
  agentId: string;
  /** What the page shows while it runs. */
  sign: string;
  /** Tells its own success and failure: it ends after the page was left, too. */
  steps: () => Promise<void>;
}

/** What starts or changes an agent's schedule, one at a time per agent. It
 *  belongs to the query client, not to the component that began it: it goes on
 *  to its end when the tab is left, and whoever comes back still finds it. */
export function useScheduleWork(agentId: string) {
  const qc = useQueryClient();
  const { mutate } = useMutation({
    mutationKey: [KEY],
    mutationFn: ({ steps }: Work) => steps(),
  });
  const running = useMutationState({
    filters: { mutationKey: [KEY], status: "pending" },
    select: ({ state }) => {
      const { agentId, sign } = state.variables as Work;
      return { agentId, sign };
    },
  });
  return {
    /** The running work's sign, or undefined while none runs. */
    sign: running.find((one) => one.agentId === agentId)?.sign,
    run: (sign: string, steps: Work["steps"]) => {
      // Asked of the cache: a second click may come before the page is locked.
      const busy = qc.getMutationCache().findAll({
        mutationKey: [KEY],
        status: "pending",
        predicate: ({ state }) => (state.variables as unknown as Work).agentId === agentId,
      });
      if (busy.length === 0) mutate({ agentId, sign, steps });
    },
  };
}
