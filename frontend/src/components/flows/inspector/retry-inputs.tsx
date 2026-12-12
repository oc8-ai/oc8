// An agent or for-each stage's retries and time limit: per attempt, or per
// item. An empty time limit means none.

import {
  MAX_RETRIES,
  MAX_TIMEOUT_MINUTES,
  MIN_TIMEOUT_MINUTES,
} from "@/components/flows/flow-draft";
import type { RetryDraft } from "@/components/flows/flow-draft";
import { FIELD, HINT } from "@/components/flows/inspector/fields";
import { useT } from "@/lib/i18n";

export function RetryInputs({
  per,
  value,
  onChange,
}: {
  per: "attempt" | "item";
  value: RetryDraft;
  onChange: (over: Partial<RetryDraft>) => void;
}) {
  const t = useT();
  return (
    <div className="grid gap-1.5">
      <div className="grid gap-3 sm:grid-cols-2">
        <label className="grid gap-1.5">
          <span>{t("Retries", "Wiederholungen")}</span>
          <input
            type="number"
            aria-label={t("Retries", "Wiederholungen")}
            min={0}
            max={MAX_RETRIES}
            value={value.retries}
            onChange={(e) => onChange({ retries: Number(e.target.value) })}
            className={FIELD}
          />
        </label>
        <label className="grid gap-1.5">
          <span>{t("Time limit (minutes)", "Zeitlimit (Minuten)")}</span>
          <input
            type="number"
            aria-label={t("Time limit (minutes)", "Zeitlimit (Minuten)")}
            min={MIN_TIMEOUT_MINUTES}
            max={MAX_TIMEOUT_MINUTES}
            value={value.timeoutMinutes}
            placeholder={t("none", "keins")}
            onChange={(e) => onChange({ timeoutMinutes: e.target.value })}
            className={FIELD}
          />
        </label>
      </div>
      <span className={HINT}>
        {per === "attempt"
          ? t(
              "A failed attempt (no result, an error, past its time limit) starts again up to 3 times; the time limit counts per attempt, only while the run is working.",
              "Ein fehlgeschlagener Versuch (kein Ergebnis, ein Fehler, über dem Zeitlimit) startet bis zu 3-mal neu; das Zeitlimit gilt pro Versuch und zählt nur, solange der Lauf arbeitet.",
            )
          : t(
              "A failed item starts again up to 3 times; the time limit counts per item, only while its run is working.",
              "Ein fehlgeschlagener Eintrag startet bis zu 3-mal neu; das Zeitlimit gilt pro Eintrag und zählt nur, solange sein Lauf arbeitet.",
            )}
      </span>
    </div>
  );
}
