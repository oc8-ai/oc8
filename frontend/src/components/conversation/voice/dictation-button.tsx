// The composer's mic and the dictation's live region (spec 2026-11-27 §5.4,
// 2026-12-08 goal 6). The recording itself is `useDictation`; while it records
// or transcribes, the composer shows the recording bar instead of its row.
import { Mic } from "lucide-react";

import { useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";

import { COUNTDOWN_FROM_MS, formatClock, useElapsed } from "./recorder";
import type { Dictation } from "./use-dictation";

/** How often the live region says the time (spec: at most every 5 s). */
const ANNOUNCE_EVERY_MS = 5_000;

/** The mic in the composer's row; the recording bar takes over once it records. */
export function DictationButton({
  dictation,
  className,
}: {
  dictation: Dictation;
  className?: string;
}) {
  const t = useT();
  if (!dictation.available) return null;
  const label = t("Dictate a message", "Nachricht diktieren");
  return (
    <button
      type="button"
      onClick={() => void dictation.begin()}
      disabled={dictation.phase !== "idle"}
      aria-label={label}
      title={label}
      className={cn(
        className,
        "text-muted-foreground hover:bg-muted hover:text-foreground disabled:opacity-50",
      )}
    >
      <Mic className="size-4" aria-hidden />
    </button>
  );
}

/** The dictation's live region: the time at most every 5 s while it records,
 *  once that it is about to stop, and once while it is transcribed. Kept
 *  mounted outside the composer's row, which is hidden while recording. */
export function DictationStatus({ dictation }: { dictation: Dictation }) {
  const t = useT();
  // Said every 5 s at most, so a once-a-second tick is enough.
  const elapsed = useElapsed(dictation.phase === "recording" ? dictation.startedAt : null, 1_000);
  const said = formatClock(Math.floor(elapsed / ANNOUNCE_EVERY_MS) * ANNOUNCE_EVERY_MS);
  return (
    <span role="status" aria-live="polite" className="sr-only">
      {dictation.phase === "recording"
        ? elapsed >= COUNTDOWN_FROM_MS
          ? t("Recording. It stops in 30 seconds.", "Aufnahme läuft. Sie endet in 30 Sekunden.")
          : t(`Recording ${said}`, `Aufnahme ${said}`)
        : dictation.phase === "transcribing"
          ? t("Turning your dictation into text …", "Dein Diktat wird in Text umgewandelt …")
          : ""}
    </span>
  );
}
