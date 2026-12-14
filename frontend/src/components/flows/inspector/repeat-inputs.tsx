// A stage's optional repeat: back to a stage it waits for (directly or
// through others), on one of its outcomes, 1 to 5 times.

import {
  MAX_REPEAT_MAX,
  MIN_REPEAT_MAX,
  repeatWhenOptions,
  type RepeatDraft,
  type StageDraft,
} from "@/components/flows/flow-draft";
import { FIELD } from "@/components/flows/inspector/fields";
import { InfoTip } from "@/components/flows/inspector/section";
import { useT } from "@/lib/i18n";

/** Offered once something runs before the stage; kept in view while a rule
 *  is set, so a rule gone stale can be fixed or turned off. `onChange(true)`
 *  turns it on with defaults. */
export function RepeatInputs({
  stage,
  backTo,
  problems,
  onChange,
}: {
  stage: StageDraft;
  backTo: string[];
  problems: string[];
  onChange: (repeat: RepeatDraft | null | true) => void;
}) {
  const t = useT();
  const rule = stage.repeat;
  if (backTo.length === 0 && !rule) return null;
  const set = (over: Partial<RepeatDraft>) => rule && onChange({ ...rule, ...over });
  return (
    <div className="grid gap-1.5">
      <div className="inline-flex items-center gap-1.5">
        <label className="inline-flex items-center gap-1.5">
          <input
            type="checkbox"
            aria-label={t("Go back", "Zurück")}
            checked={rule !== null}
            onChange={(e) => onChange(e.target.checked ? true : null)}
          />
          <span>{t("Go back on…", "Zurück bei…")}</span>
        </label>
        <InfoTip
          about={t("Go back", "Zurück")}
          text={t(
            "The stage it goes back to and everything after it run again as a new round; after the last round the outcome counts as usual. Inside that round {{repeat.reason}}, {{repeat.round}} and {{repeat.previous}} say why, which round, and what the stage handed back last time.",
            "Die Stufe, zu der es zurückgeht, und alles danach laufen als neue Runde erneut; nach der letzten Runde gilt das Ergebnis wie sonst. In dieser Runde sagen {{repeat.reason}}, {{repeat.round}} und {{repeat.previous}}, warum, welche Runde und was die Stufe beim letzten Mal zurückgegeben hat.",
          )}
        />
      </div>
      {rule && (
        <>
          <div className="grid gap-3 sm:grid-cols-3">
            <label className="grid gap-1.5">
              <span>{t("Outcome", "Ergebnis")}</span>
              <select
                aria-label={t("Go back when", "Zurück bei")}
                value={rule.when}
                onChange={(e) => set({ when: e.target.value })}
                className={`${FIELD} font-mono text-xs`}
              >
                {repeatWhenOptions(stage.kind).map((o) => (
                  <option key={o} value={o}>
                    {o}
                  </option>
                ))}
              </select>
            </label>
            <label className="grid gap-1.5">
              <span>{t("Back to", "Zurück zu")}</span>
              <select
                aria-label={t("Go back to", "Zurück zu")}
                value={rule.backTo}
                onChange={(e) => set({ backTo: e.target.value })}
                className={`${FIELD} font-mono text-xs`}
              >
                {!backTo.includes(rule.backTo) && (
                  // A stage since renamed, removed or no longer waited for.
                  <option value={rule.backTo} disabled>
                    {rule.backTo || t("Select…", "Auswählen…")}
                  </option>
                )}
                {backTo.map((id) => (
                  <option key={id} value={id}>
                    {id}
                  </option>
                ))}
              </select>
            </label>
            <label className="grid gap-1.5">
              <span>{t("At most (times)", "Höchstens (mal)")}</span>
              <input
                type="number"
                aria-label={t("Go back at most (times)", "Höchstens zurück (mal)")}
                min={MIN_REPEAT_MAX}
                max={MAX_REPEAT_MAX}
                value={rule.max}
                onChange={(e) => set({ max: Number(e.target.value) })}
                className={FIELD}
              />
            </label>
          </div>
          {problems.map((p) => (
            <p key={p} className="text-[11px] text-[color:var(--status-error)]">
              {p.charAt(0).toUpperCase() + p.slice(1)}
            </p>
          ))}
        </>
      )}
    </div>
  );
}
