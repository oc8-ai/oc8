// A stop that is on its way (agent control design §3).
//
// A stop is cooperative: the run ends at its next step boundary, which can be
// a long model or tool call away. So once a stop is asked the control says
// "Wird gestoppt …" instead of offering Stop again, and if the run is still
// going after FORCE_STOP_AFTER_MS it offers "Stopp erzwingen", which aborts
// the call in flight (the same permission as the stop).
import { useEffect, useState } from "react";
import { Loader2, OctagonX } from "lucide-react";
import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";

export const FORCE_STOP_AFTER_MS = 15_000;

/** What a stop or cancel answers: the run's current state, whether it is
 *  still on its way to ending (false once it has ended, e.g. a forced stop of
 *  a run nothing owns any more), and when the stop was first asked. */
export interface StopAnswer {
  state?: string;
  stopping?: boolean;
  stopRequestedAt?: string | null;
}

const parsed = (at: string | null | undefined) => {
  const ms = at ? Date.parse(at) : NaN;
  return Number.isFinite(ms) ? ms : null;
};

/** The stop on its way for `runId`, the run still going (null once it
 *  ended). `requestedAt` is the server's record of the stop (the run's
 *  `stopRequestedAt`), so a reload or another viewer sees it too and the
 *  wait for "Stopp erzwingen" counts from the first request -- already
 *  forceable when that is FORCE_STOP_AFTER_MS ago. Without it, a stop asked
 *  here counts from its answer. Keyed to the run and the request: another
 *  run, or a new request, starts its own wait. */
export function useStopping(runId: string | null, requestedAt?: string | null) {
  const [local, setLocal] = useState<{ id: string; since: number } | null>(null);
  const since =
    runId === null ? null : (parsed(requestedAt) ?? (local?.id === runId ? local.since : null));
  const key = runId !== null && since !== null ? `${runId}@${since}` : null;
  const [forceableKey, setForceableKey] = useState<string | null>(null);
  useEffect(() => {
    if (key === null || since === null) return;
    const wait = since + FORCE_STOP_AFTER_MS - Date.now();
    if (wait <= 0) {
      setForceableKey(key);
      return;
    }
    const timer = setTimeout(() => setForceableKey(key), wait);
    return () => clearTimeout(timer);
  }, [key, since]);
  return {
    stopping: key !== null,
    /** Still running FORCE_STOP_AFTER_MS after the stop was asked. */
    forceable: key !== null && forceableKey === key,
    /** Record the stop's answer for `id`: stopping unless it already ended. */
    stopped(id: string, answer?: StopAnswer | void) {
      if (answer && answer.stopping === false) return;
      setLocal({ id, since: parsed(answer?.stopRequestedAt) ?? Date.now() });
    },
  };
}

export function StoppingNotice({
  forceable,
  forcing,
  onForce,
  className,
}: {
  forceable: boolean;
  forcing: boolean;
  onForce: () => void;
  className?: string;
}) {
  const t = useT();
  return (
    <span className={cn("inline-flex items-center gap-2", className)}>
      <span
        role="status"
        className="inline-flex items-center gap-1.5 text-xs text-muted-foreground"
      >
        <Loader2 className="size-3 animate-spin" aria-hidden />
        {t("Stopping …", "Wird gestoppt …")}
      </span>
      {forceable && (
        <button
          type="button"
          onClick={onForce}
          disabled={forcing}
          title={t(
            "Abort the call in flight and end the run now",
            "Den laufenden Aufruf abbrechen und den Lauf sofort beenden",
          )}
          className="inline-flex items-center gap-1.5 rounded-md border border-[color:var(--status-error)]/40 px-2.5 py-1.5 text-xs font-medium text-[color:var(--status-error)] transition hover:bg-[color:var(--status-error)]/10 disabled:cursor-not-allowed disabled:opacity-50"
        >
          <OctagonX className="size-3.5" aria-hidden />
          {t("Force stop", "Stopp erzwingen")}
        </button>
      )}
    </span>
  );
}
