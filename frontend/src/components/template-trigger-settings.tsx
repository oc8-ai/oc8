// The triggers a template brings, as the hire wizard's last step shows them.
// A schedule is a line. A trigger a capa brings ("when a message arrives")
// is created only for a capa a login was chosen for, and shows the capa's own
// settings form (`TriggerSettingsForm`), filled from what the template
// starts it with: what only the person hiring knows -- which channels a bot
// watches -- is filled in here instead of failing the hire or being left to
// chance. The agent does not exist yet: choices that come from the connection
// (the channels a bot can see) are read through the login chosen for the
// capa, and typed where that login cannot be asked.
import { Zap } from "lucide-react";

import { fill } from "@/components/connections/texts";
import { eventSourceName } from "@/components/polled-event-trigger";
import {
  type TriggerSettings,
  TriggerSettingsForm,
  initialSettings,
  settingProblems,
} from "@/components/trigger-settings";
import type {
  HireTriggerSettingsBody,
  TemplateTriggerPreview,
  TriggerEventDTO,
  TriggerSettingsLogin,
} from "@/lib/hooks";
import { resolveTranslation, useLang, useT } from "@/lib/i18n";

type Translate = (en: string, de?: string) => string;

/** One template trigger the hire creates. */
export interface TemplateTriggerRow {
  /** Its position in the template's triggers: how the hire names it. */
  index: number;
  trigger: TemplateTriggerPreview;
  /** The capa's declaration of its event, when it takes settings. */
  event?: TriggerEventDTO;
}

/** The template's triggers a hire with these chosen capas creates: every
 *  schedule, and an event trigger only for a capa a login was chosen for. */
export function templateTriggerRows(
  triggers: TemplateTriggerPreview[],
  chosen: string[],
  events: TriggerEventDTO[] | undefined,
): TemplateTriggerRow[] {
  return triggers
    .map((trigger, index) => ({
      index,
      trigger,
      event:
        trigger.kind === "event"
          ? (events ?? []).find(
              (e) => e.polled && e.source === trigger.source && e.type === trigger.eventType,
            )
          : undefined,
    }))
    .filter((row) => row.trigger.kind !== "event" || chosen.includes(row.trigger.source ?? ""));
}

/** The settings a row's form shows: what the person changed, else what the
 *  template starts the trigger with (each default where it names nothing). */
export function templateTriggerSettings(
  row: TemplateTriggerRow & { event: TriggerEventDTO },
  edited: Record<number, TriggerSettings>,
): TriggerSettings {
  return edited[row.index] ?? initialSettings(row.event, row.trigger.config ?? undefined);
}

const withForm = (
  row: TemplateTriggerRow,
): row is TemplateTriggerRow & { event: TriggerEventDTO } =>
  !!row.event && row.event.config.length > 0;

/** What plainly cannot be saved yet, by trigger position and setting key. */
export function templateTriggerProblems(
  rows: TemplateTriggerRow[],
  edited: Record<number, TriggerSettings>,
  t: Translate,
): Record<number, Record<string, string>> {
  const out: Record<number, Record<string, string>> = {};
  for (const row of rows.filter(withForm)) {
    const problems = settingProblems(row.event, templateTriggerSettings(row, edited), t);
    if (Object.keys(problems).length > 0) out[row.index] = problems;
  }
  return out;
}

/** The hire body's `triggerSettings`: only the triggers the person changed,
 *  so a template hired as it is behaves exactly as the template says. */
export function templateTriggerBody(
  rows: TemplateTriggerRow[],
  edited: Record<number, TriggerSettings>,
): HireTriggerSettingsBody[] {
  return rows
    .filter(withForm)
    .filter((row) => edited[row.index] !== undefined)
    .map((row) => ({ trigger: row.index, settings: edited[row.index] }));
}

export function TemplateTriggerList({
  rows,
  edited,
  onEdit,
  problems = {},
  loginFor = () => undefined,
}: {
  rows: TemplateTriggerRow[];
  edited: Record<number, TriggerSettings>;
  onEdit: (index: number, next: TriggerSettings) => void;
  problems?: Record<number, Record<string, string>>;
  /** The login chosen for a capa, to read a setting's choices through. */
  loginFor?: (source: string) => TriggerSettingsLogin | undefined;
}) {
  const t = useT();
  const { lang } = useLang();
  const forms = rows.filter(withForm);
  return (
    <div className="space-y-3">
      <ul className="space-y-1 text-sm">
        {rows
          .filter((row) => !withForm(row))
          .map((row) => (
            <li key={row.index}>
              <span className="flex items-center gap-1.5">
                <Zap className="h-3.5 w-3.5 text-primary" />{" "}
                {row.trigger.kind === "event"
                  ? `${row.trigger.taskText} (${row.trigger.source ?? ""}: ${row.trigger.eventType ?? ""})`
                  : row.trigger.kind === "webhook"
                    ? `${row.trigger.taskText} (${t("Webhook, with a new address", "Webhook, mit neuer Adresse")})`
                    : `${row.trigger.taskText} (${row.trigger.cronExpression ?? ""})`}
              </span>
              <Precondition text={row.trigger.precondition} />
            </li>
          ))}
      </ul>
      {forms.map((row) => {
        const title = `${eventSourceName(row.event, lang)}: ${resolveTranslation(
          row.event.label,
          row.event.labelTranslations,
          lang,
        )}`;
        return (
          <fieldset
            key={row.index}
            className="space-y-3 rounded-md border border-border bg-background/30 p-3"
          >
            <legend className="flex items-center gap-1.5 px-1 text-sm font-medium">
              <Zap className="h-3.5 w-3.5 text-primary" /> {title}
            </legend>
            <p className="text-[11px] text-muted-foreground">{row.trigger.taskText}</p>
            <Precondition text={row.trigger.precondition} />
            <TriggerSettingsForm
              login={loginFor(row.event.source)}
              event={row.event}
              settings={templateTriggerSettings(row, edited)}
              onChange={(next) => onEdit(row.index, next)}
              problems={problems[row.index]}
            />
          </fieldset>
        );
      })}
      {forms.length > 0 && (
        <p className="text-[11px] text-muted-foreground">
          {t(
            "Saved once you hire the agent. A trigger whose settings are not enough to listen yet is created switched off: complete it on the agent's page and switch it on there.",
            "Wird gespeichert, sobald du den Agenten einstellst. Ein Auslöser, dessen Einstellungen noch nicht zum Zuhören reichen, wird ausgeschaltet angelegt: Vervollständige ihn auf der Seite des Agenten und schalte ihn dort ein.",
          )}
        </p>
      )}
    </div>
  );
}

/** A copied event trigger's condition, read-only, on one line. */
function Precondition({ text }: { text?: string | null }) {
  const t = useT();
  if (!text?.trim()) return null;
  return (
    <p className="truncate pl-5 text-[11px] text-muted-foreground" title={text}>
      {fill(t("Only if: {condition}", "Nur wenn: {condition}"), { condition: text })}
    </p>
  );
}
