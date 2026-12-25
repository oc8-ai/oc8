import { useMutation, useMutationState, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";

import { useT } from "@/lib/i18n";

const KEY = "schedule-work";
/** How long a step waits for the server. A request that never answers would
 *  otherwise keep everything locked until the page is loaded again. */
const ANSWER_WITHIN_MS = 30_000;

/** What the steps of a work are handed. */
export interface Step {
  /** The request's answer; fails when none comes in time. What the server made
   *  of it is not known then. */
  answered: <T>(request: Promise<T>) => Promise<T>;
  /** Says what failed, for which agent, and why. The person may be on another
   *  agent's page by now. */
  failed: (what: string, why: string) => void;
}

interface Work {
  agentId: string;
  /** What the page shows while it runs. */
  sign: string;
  /** Tells its own success and failure: it ends after the page was left, too. */
  steps: (step: Step) => Promise<void>;
}

/** The server's own reason (a 422 for an unreadable cron, a 502 when a deploy
 *  replaced the backend mid-request) tells a person whether to retry or to fix
 *  something, so it goes into the message. */
export function reasonOf(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function within<T>(request: Promise<T>, silence: string): Promise<T> {
  let timer: ReturnType<typeof setTimeout>;
  const late = new Promise<never>((_, reject) => {
    timer = setTimeout(() => reject(new Error(silence)), ANSWER_WITHIN_MS);
  });
  return Promise.race([request, late]).finally(() => clearTimeout(timer));
}

/** What starts, changes or stops an agent's schedule or webhooks, one at a time
 *  per agent. It belongs to the query client, not to the component that began
 *  it: it goes on to its end when the tab is left, and whoever comes back still
 *  finds it. */
export function useScheduleWork(agentId: string, agentName: string) {
  const t = useT();
  const qc = useQueryClient();
  const { mutate } = useMutation({
    mutationKey: [KEY],
    mutationFn: ({ agentId, steps }: Work) =>
      steps({
        answered: (request) =>
          within(request, t("The server did not answer.", "Der Server hat nicht geantwortet.")),
        failed: (what, why) => {
          toast.error(what, { description: `${agentName} · ${why}` });
          // What the server did before it failed is not known here.
          void qc.invalidateQueries({ queryKey: ["agent-triggers", agentId] });
        },
      }),
  });
  const running = useMutationState({
    filters: { mutationKey: [KEY], status: "pending" },
    select: ({ state }) => {
      const { agentId, sign } = state.variables as Work;
      return { agentId, sign };
    },
  });
  const run = (sign: string, steps: Work["steps"]) => {
    // Asked of the cache: a second click may come before the page is locked.
    const busy = qc.getMutationCache().findAll({
      mutationKey: [KEY],
      status: "pending",
      predicate: ({ state }) => (state.variables as unknown as Work).agentId === agentId,
    });
    if (busy.length === 0) mutate({ agentId, sign, steps });
  };
  return {
    /** The running work's sign, or undefined while none runs. */
    sign: running.find((one) => one.agentId === agentId)?.sign,
    run,
    /** A work of one request. */
    change: (sign: string, request: () => Promise<unknown>, couldNot: string, done?: () => void) =>
      run(sign, async ({ answered, failed }) => {
        try {
          await answered(request());
        } catch (error) {
          return failed(couldNot, reasonOf(error));
        }
        done?.();
      }),
  };
}
