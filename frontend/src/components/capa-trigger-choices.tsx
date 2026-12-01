// The hire wizard's choice of a trigger a capa brings ("From your apps"),
// next to on demand, schedule and webhook: one tile per polled event of the
// organisation's enabled capas. A tile can be chosen once the capa's tools are
// among the new agent's tools with a login picked for them -- the trigger
// listens on that login; otherwise it is shown disabled and says what is
// missing. The chosen event's settings are the capa's own declaration
// (`TriggerSettingsForm`); the agent does not exist yet, so choices that
// would come from its connection are typed and can be refined on the agent's
// page afterwards.
import { Inbox } from "lucide-react";

import { defaultTaskText, eventSourceName } from "@/components/polled-event-trigger";
import {
  type TriggerSettings,
  TriggerSettingsForm,
  initialSettings,
} from "@/components/trigger-settings";
import type { TriggerEventDTO } from "@/lib/hooks";
import { type Lang, resolveTranslation, useLang, useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";

/** The wizard's id of a capa event among its trigger choices. */
export function capaTriggerId(event: { source: string; type: string }): string {
  return `event:${event.source}:${event.type}`;
}

/** The event a trigger choice id names, if it names one. */
export function capaTriggerEvent(
  events: TriggerEventDTO[] | undefined,
  id: string,
): TriggerEventDTO | undefined {
  return (events ?? []).find((event) => event.polled && capaTriggerId(event) === id);
}

/** What a new trigger on the event starts with in the wizard. */
export function capaTriggerDraft(
  event: TriggerEventDTO,
  t: (en: string, de?: string) => string,
  lang: Lang,
): { settings: TriggerSettings; taskText: string } {
  return {
    settings: initialSettings(event, undefined),
    taskText: defaultTaskText(event, t, lang),
  };
}

export function CapaTriggerChoices({
  events,
  tools,
  logins,
  pickable,
  selected,
  onSelect,
  settings,
  onSettings,
  taskText,
  onTaskText,
  problems,
}: {
  /** Every event the organisation's capas declare (GET /trigger-events). */
  events: TriggerEventDTO[];
  /** The tool keys chosen for the new agent. */
  tools: string[];
  /** Tool key -> the login picked for it. */
  logins: Record<string, string>;
  /** The tool keys whose login is picked in the wizard (a stored login). An
   *  app that signs in through a connection of its own (OAuth, a personal
   *  account) is not among them: its trigger is added after hiring. */
  pickable: string[];
  /** The chosen trigger id (`capaTriggerId`), or a standard kind. */
  selected: string;
  onSelect: (id: string, event: TriggerEventDTO) => void;
  settings: TriggerSettings;
  onSettings: (next: TriggerSettings) => void;
  taskText: string;
  onTaskText: (next: string) => void;
  problems?: Record<string, string>;
}) {
  const t = useT();
  const { lang } = useLang();
  const polled = events.filter((event) => event.polled && event.toolKey);
  if (polled.length === 0) return null;
  const chosen = polled.find((event) => capaTriggerId(event) === selected);

  return (
    <div role="group" aria-label={t("From your apps", "Aus deinen Apps")} className="mt-3">
      <div className="mb-1.5 text-[10px] uppercase tracking-widest text-muted-foreground">
        {t("From your apps", "Aus deinen Apps")}
      </div>
      <div className="grid gap-2 sm:grid-cols-3">
        {polled.map((event) => {
          const id = capaTriggerId(event);
          const app = eventSourceName(event, lang);
          const label = resolveTranslation(event.label, event.labelTranslations, lang);
          const hasTool = !!event.toolKey && tools.includes(event.toolKey);
          const hasLogin = hasTool && !!logins[event.toolKey ?? ""];
          const hint = !hasTool
            ? t(
                "Add the {app} tools in the Tools step to use this trigger.",
                "Füge im Schritt Tools die {app}-Tools hinzu, um diesen Auslöser zu nutzen.",
              ).replace("{app}", app)
            : hasLogin
              ? ""
              : pickable.includes(event.toolKey ?? "")
                ? t(
                    "Pick a login for {app} in the Tools step to use this trigger.",
                    "Wähle im Schritt Tools eine Anmeldung für {app}, um diesen Auslöser zu nutzen.",
                  ).replace("{app}", app)
                : t(
                    "{app} signs in after hiring: add this trigger on the agent's page once the agent is connected.",
                    "{app} meldet sich nach dem Einstellen an: Füge diesen Auslöser auf der Seite des Agenten hinzu, sobald der Agent verbunden ist.",
                  ).replace("{app}", app);
          const on = selected === id;
          return (
            <button
              key={id}
              type="button"
              disabled={!hasLogin}
              aria-pressed={on}
              aria-label={`${app}: ${label}`}
              title={hint || undefined}
              onClick={() => onSelect(id, event)}
              className={cn(
                "inline-flex flex-col items-center gap-1 rounded-md border px-3 py-3 text-xs transition",
                on
                  ? "border-primary bg-primary/10 text-primary"
                  : "border-border bg-background/30 text-muted-foreground hover:border-primary/40 hover:text-foreground",
                !hasLogin && "cursor-not-allowed border-dashed opacity-60 hover:border-border",
              )}
            >
              <Inbox className="h-4 w-4" />
              <span className="text-[10px] uppercase tracking-widest">{app}</span>
              <span>{label}</span>
              {hint && <span className="text-center text-[10px] normal-case">{hint}</span>}
            </button>
          );
        })}
      </div>
      {chosen && (
        <div className="mt-3 space-y-3 rounded-md border border-border bg-background/30 p-3">
          <TriggerSettingsForm
            event={chosen}
            settings={settings}
            onChange={onSettings}
            problems={problems}
          />
          <label className="block text-sm">
            <span className="text-[11px] text-muted-foreground">{t("Task", "Aufgabe")}</span>
            <textarea
              value={taskText}
              onChange={(e) => onTaskText(e.target.value)}
              rows={3}
              className="mt-1 w-full rounded-md border border-border bg-background/40 px-3 py-2 text-sm outline-none focus:border-primary/50"
            />
          </label>
          <p className="text-[11px] text-muted-foreground">
            {t(
              "Saved once you hire the agent. On the agent's page you can pick values from the connection and add more triggers.",
              "Wird gespeichert, sobald du den Agenten einstellst. Auf der Seite des Agenten kannst du Werte aus der Verbindung wählen und weitere Auslöser hinzufügen.",
            )}
          </p>
        </div>
      )}
    </div>
  );
}
