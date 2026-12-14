// An agent or for-each stage's retries and time limit: per attempt, or per
// item. An empty time limit means none.

import {
  MAX_RETRIES,
  MAX_TIMEOUT_MINUTES,
  MIN_TIMEOUT_MINUTES,
} from "@/components/flows/flow-draft";
import type { FlowProblem, RetryDraft } from "@/components/flows/flow-draft";
import { FIELD } from "@/components/flows/inspector/fields";
import { Field } from "@/components/flows/inspector/section";
import { useT } from "@/lib/i18n";

export function RetryInputs({
  per,
  value,
  onChange,
  problems = [],
}: {
  per: "attempt" | "item";
  value: RetryDraft;
  onChange: (over: Partial<RetryDraft>) => void;
  /** The stage's problems; those of `retries` and `timeout` show here. */
  problems?: FlowProblem[];
}) {
  const t = useT();
  const info =
    per === "attempt"
      ? t(
          "A failed attempt (no result, an error, past its time limit) starts again up to 3 times; the time limit counts per attempt, only while the run is working.",
          "Ein fehlgeschlagener Versuch (kein Ergebnis, ein Fehler, über dem Zeitlimit) startet bis zu 3-mal neu; das Zeitlimit gilt pro Versuch und zählt nur, solange der Lauf arbeitet.",
        )
      : t(
          "A failed item starts again up to 3 times; the time limit counts per item, only while its run is working.",
          "Ein fehlgeschlagener Eintrag startet bis zu 3-mal neu; das Zeitlimit gilt pro Eintrag und zählt nur, solange sein Lauf arbeitet.",
        );
  return (
    <div className="grid gap-3 sm:grid-cols-2">
      <Field
        fieldKey="retries"
        label={t("Retries", "Wiederholungen")}
        info={info}
        hint={t("0 to 3", "0 bis 3")}
        problems={problems.filter((p) => p.fieldKey === "retries")}
      >
        <input
          type="number"
          aria-label={t("Retries", "Wiederholungen")}
          min={0}
          max={MAX_RETRIES}
          value={value.retries}
          onChange={(e) => onChange({ retries: Number(e.target.value) })}
          className={FIELD}
        />
      </Field>
      <Field
        fieldKey="timeout"
        label={t("Time limit (minutes)", "Zeitlimit (Minuten)")}
        hint={per === "attempt" ? t("Per attempt", "Pro Versuch") : t("Per item", "Pro Eintrag")}
        problems={problems.filter((p) => p.fieldKey === "timeout")}
      >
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
      </Field>
    </div>
  );
}
