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

/** What a stop or cancel answers: the run's current state, and whether it is
 *  still on its way to ending (false once it has ended, e.g. a forced stop of
 *  a run nothing owns any more). */
export interface StopAnswer {
  state?: string;
  stopping?: boolean;
}

/** The stop asked for `runId`, the run still going (null once it ended).
 *  Keyed to the run: another run, or none, reads as not stopping. */
export function useStopping(runId: string | null) {
  const [stoppingId, setStoppingId] = useState<string | null>(null);
  const [forceableId, setForceableId] = useState<string | null>(null);
  useEffect(() => {
    if (!stoppingId) return;
    const timer = setTimeout(() => setForceableId(stoppingId), FORCE_STOP_AFTER_MS);
    return () => clearTimeout(timer);
  }, [stoppingId]);
  const stopping = runId !== null && stoppingId === runId;
  return {
    stopping,
    /** Still running FORCE_STOP_AFTER_MS after the stop was asked. */
    forceable: stopping && forceableId === runId,
    /** Record the stop's answer for `id`: stopping unless it already ended. */
    stopped(id: string, answer?: StopAnswer | void) {
      if (answer && answer.stopping === false) return;
      setStoppingId(id);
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
