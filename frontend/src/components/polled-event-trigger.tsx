// The triggers of an agent on one polled event a capa brings
// (`oc8.events.sources`), e.g. "On new email" or "New message": core polls an
// outside system through the agent's own fixed login for the capa's tools and
// starts the agent for each new thing. The login is shown, never picked here
// -- it is the agent's tool setting; without one the panel says which app to
// connect. An agent may have several triggers on the event, each with a name
// and its own settings (`TriggerDecl.config`, rendered by
// `TriggerSettingsForm`): they are listed with their settings at a glance and
// can be added, edited, switched on and off and removed. One incoming event
// still starts one run. The task text gets the event appended as data, and
// the poll status shows when it last worked and what failed. An optional
// precondition ("Only start if ...") is checked on each event before its run
// starts; an event it skips shows as "Condition not met".
import { useEffect, useState } from "react";
import { Link } from "@tanstack/react-router";
import { Pencil, Plus, Save, Trash2 } from "lucide-react";
import { toast } from "sonner";

import { TriggerOwner } from "@/components/connections/trigger-owner";
import {
  type TriggerSettings,
  TriggerSettingsForm,
  TriggerSwitch,
  initialSettings,
  settingProblems,
  TriggerSettingsSummary,
} from "@/components/trigger-settings";
import { type AgentToolAccess, useAgentToolAccess } from "@/lib/connections";
import {
  EVENT_TARGET_CHANGED,
  NEEDS_CONFIRMATION,
  SETTINGS_INCOMPLETE,
  type TriggerDTO,
  type TriggerEventDTO,
  useCreateAgentTrigger,
  useDeleteAgentTrigger,
  useUpdateAgentTrigger,
} from "@/lib/hooks";
import { type Lang, resolveTranslation, useLang, useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";

type Translate = (en: string, de?: string) => string;

/** Each event's tab name: its `editorLabel` (else its label), translated by
 *  its capa; two equal names get their capa's name in parentheses. */
export function polledEventTabLabels(
  events: TriggerEventDTO[],
  _t: Translate,
  lang: Lang,
): string[] {
  const names = events.map((event) =>
    event.editorLabel
      ? resolveTranslation(event.editorLabel, event.editorLabelTranslations, lang)
      : resolveTranslation(event.label, event.labelTranslations, lang),
  );
  return names.map((name, i) =>
    names.filter((other) => other === name).length > 1
      ? `${name} (${resolveTranslation(events[i].sourceLabel, events[i].sourceLabelTranslations, lang)})`
      : name,
  );
}

function formatWhen(iso: string, lang: Lang): string {
  return new Date(iso).toLocaleString(lang === "de" ? "de-DE" : "en-US", {
    dateStyle: "short",
    timeStyle: "short",
  });
}

/** The trigger's target, named the way the API takes it: the agent's fixed
 *  login for the event's tools, a credential or an OAuth connection. */
function targetOf(login: AgentToolAccess | undefined) {
  if (login?.credentialId) return { eventTargetCredentialId: login.credentialId };
  if (login?.oauthConnectionId) return { eventTargetOauthConnectionId: login.oauthConnectionId };
  return null;
}

/** The longest precondition the server takes (`MAX_PRECONDITION_CHARS`). */
const MAX_PRECONDITION_CHARS = 1000;

/** The skip reason the server records when a precondition did not hold
 *  (`oc8.events.sources.CONDITION_NOT_MET`). */
const CONDITION_NOT_MET = "Condition not met";

/** How many triggers an agent may have on one event (the server's cap). */
export const MAX_TRIGGERS_PER_EVENT = 10;

/** The capa an event comes from, by its display name. */
export function eventSourceName(event: TriggerEventDTO, lang: Lang): string {
  return resolveTranslation(event.sourceLabel || event.source, event.sourceLabelTranslations, lang);
}

/** The task a new trigger on the event starts with: the capa's suggestion. */
export function defaultTaskText(event: TriggerEventDTO, t: Translate, lang: Lang): string {
  return event.taskDefault
    ? resolveTranslation(event.taskDefault, event.taskDefaultTranslations, lang)
    : t("Take care of what just arrived.", "Kümmere dich um das, was gerade angekommen ist.");
}

export function PolledEventTriggerPanel({
  agentId,
  agentName,
  event,
  triggers,
}: {
  agentId: string;
  agentName: string;
  event: TriggerEventDTO;
  /** The agent's triggers on this event, oldest first. */
  triggers: TriggerDTO[];
}) {
  const t = useT();
  const { lang } = useLang();
  const { data: access } = useAgentToolAccess(agentId);
  const createTrigger = useCreateAgentTrigger();
  const updateTrigger = useUpdateAgentTrigger();
  const deleteTrigger = useDeleteAgentTrigger();
  const login = access?.find(
    (row) =>
      row.toolKey === event.toolKey &&
      row.mode === "fixed" &&
      (!!row.credentialId || !!row.oauthConnectionId),
  );
  const target = targetOf(login);
  const sourceName = eventSourceName(event, lang);
  // Which trigger the form edits: one of the agent's, or "new".
  const [editing, setEditing] = useState<string>(() => triggers[0]?.id ?? "new");
  const trigger = triggers.find((tr) => tr.id === editing);
  const [config, setConfig] = useState<TriggerSettings>(() =>
    initialSettings(event, trigger?.eventConfig),
  );
  const [name, setName] = useState(trigger?.name ?? "");
  const [taskText, setTaskText] = useState(
    () => trigger?.taskText ?? defaultTaskText(event, t, lang),
  );
  const [precondition, setPrecondition] = useState(trigger?.precondition ?? "");
  const [showProblems, setShowProblems] = useState(false);

  useEffect(() => {
    // The first trigger arrived, or the edited one is gone: follow the list.
    if (editing !== "new" && !trigger) setEditing(triggers[0]?.id ?? "new");
    if (editing === "new" && triggers.length === 1 && !createTrigger.isPending)
      setEditing(triggers[0].id);
  }, [triggers.map((tr) => tr.id).join(",")]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    setConfig(initialSettings(event, trigger?.eventConfig));
    setName(trigger?.name ?? "");
    setTaskText(trigger?.taskText ?? defaultTaskText(event, t, lang));
    setPrecondition(trigger?.precondition ?? "");
    setShowProblems(false);
    // Only when another trigger is opened; typing must not be reset.
  }, [editing, trigger?.id]); // eslint-disable-line react-hooks/exhaustive-deps

  const onFailed = (error: unknown) =>
    toast.error(t("Couldn't save the trigger", "Auslöser konnte nicht gespeichert werden"), {
      description: error instanceof Error ? error.message : undefined,
    });
  const onSaved = () =>
    toast.success(t("Trigger saved", "Auslöser gespeichert"), { description: agentName });
  const problems = settingProblems(event, config, t);
  const hasProblems = Object.keys(problems).length > 0;
  const atCap = triggers.length >= MAX_TRIGGERS_PER_EVENT;

  function save() {
    if (!target) return;
    if (hasProblems) {
      setShowProblems(true);
      return;
    }
    if (trigger) {
      updateTrigger.mutate(
        {
          agentId,
          triggerId: trigger.id,
          eventConfig: config,
          taskText,
          name: name.trim(),
          precondition: precondition.trim(),
          ...target,
        },
        { onSuccess: onSaved, onError: onFailed },
      );
    } else {
      createTrigger.mutate(
        {
          agentId,
          kind: "event",
          eventSource: event.source,
          eventType: event.type,
          eventConfig: config,
          taskText,
          ...(name.trim() ? { name: name.trim() } : {}),
          ...(precondition.trim() ? { precondition: precondition.trim() } : {}),
        },
        {
          onSuccess: (created) => {
            onSaved();
            if (created?.id) setEditing(created.id);
          },
          onError: onFailed,
        },
      );
    }
  }

  function setEnabled(row: TriggerDTO, enabled: boolean) {
    updateTrigger.mutate(
      enabled && target
        ? { agentId, triggerId: row.id, enabled, ...target }
        : { agentId, triggerId: row.id, enabled },
      { onError: onFailed },
    );
  }

  function remove(row: TriggerDTO) {
    deleteTrigger.mutate(
      { agentId, triggerId: row.id },
      {
        onSuccess: () => toast.success(t("Trigger removed", "Auslöser entfernt")),
        onError: onFailed,
      },
    );
  }

  const toolSettings = (
    <Link
      to="/agents/$id"
      params={{ id: agentId }}
      search={{ tab: "guardrails" }}
      className="underline"
    >
      {t("Open the tool settings", "Tool-Einstellungen öffnen")}
    </Link>
  );
  const several = triggers.length > 1;
  const nameOf = (row: TriggerDTO) =>
    row.name || t("Trigger {n}", "Auslöser {n}").replace("{n}", String(triggers.indexOf(row) + 1));

  return (
    <div className="mt-4 space-y-3">
      {login ? (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border bg-background/30 px-3 py-2 text-sm">
          <div className="min-w-0">
            <div className="text-[10px] uppercase tracking-widest text-muted-foreground">
              {t("{app} login", "{app}-Anmeldung").replace("{app}", sourceName)}
            </div>
            <div className="truncate font-medium">{login.targetLabel ?? login.label}</div>
          </div>
          <span className="text-[11px] text-muted-foreground">{toolSettings}</span>
        </div>
      ) : (
        <div className="rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-sm">
          <p className="font-medium">
            {t(
              "Connect {app} for this agent first",
              "Verbinde zuerst {app} für diesen Agenten",
            ).replace("{app}", sourceName)}
          </p>
          <p className="mt-1 text-[11px] text-muted-foreground">
            {t(
              "This trigger listens on the login the agent uses for the {app} tools: give the agent these tools with a fixed login. ",
              "Dieser Auslöser hört auf die Anmeldung, die der Agent für die {app}-Tools nutzt: Gib dem Agenten diese Tools mit einer festen Anmeldung. ",
            ).replace("{app}", sourceName)}
            {toolSettings}
          </p>
        </div>
      )}

      {triggers.length > 0 && (
        <ul className="space-y-2" aria-label={t("Triggers", "Auslöser")}>
          {triggers.map((row) => {
            return (
              <li
                key={row.id}
                className={cn(
                  "rounded-md border px-3 py-2 text-sm",
                  row.id === editing ? "border-primary/50 bg-primary/5" : "border-border",
                )}
              >
                <div className="flex flex-wrap items-center gap-2">
                  <TriggerSwitch
                    checked={row.enabled}
                    onChange={(next) => setEnabled(row, next)}
                    label={
                      several
                        ? `${t("Listening", "Hört zu")}: ${nameOf(row)}`
                        : t("Listening", "Hört zu")
                    }
                    disabled={updateTrigger.isPending || (!row.enabled && !login)}
                  />
                  <span className="min-w-0 flex-1 truncate font-medium">{nameOf(row)}</span>
                  <span className="text-[11px] text-muted-foreground">
                    {row.enabled ? t("On", "An") : t("Off", "Aus")}
                  </span>
                  {login && row.id !== editing && (
                    <button
                      type="button"
                      onClick={() => setEditing(row.id)}
                      aria-label={t("Edit {name}", "{name} bearbeiten").replace(
                        "{name}",
                        nameOf(row),
                      )}
                      className="inline-flex items-center gap-1 text-[11px] text-muted-foreground transition hover:text-foreground"
                    >
                      <Pencil className="h-3 w-3" /> {t("Edit", "Bearbeiten")}
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={() => remove(row)}
                    disabled={deleteTrigger.isPending}
                    aria-label={
                      several
                        ? t("Remove {name}", "{name} entfernen").replace("{name}", nameOf(row))
                        : undefined
                    }
                    className="inline-flex items-center gap-1 text-[11px] text-muted-foreground transition hover:text-foreground disabled:opacity-50"
                  >
                    <Trash2 className="h-3 w-3" />
                    {t("Remove trigger", "Auslöser entfernen")}
                  </button>
                </div>
                <TriggerSettingsSummary agentId={agentId} event={event} stored={row.eventConfig} />
                <PollStatusLine trigger={row} pushed={!!event.pushed} />
                <TriggerOwner agentId={agentId} trigger={row} />
              </li>
            );
          })}
        </ul>
      )}

      {login && triggers.length > 0 && editing !== "new" && (
        <div>
          <button
            type="button"
            onClick={() => setEditing("new")}
            disabled={atCap}
            className="inline-flex items-center gap-1 text-[11px] text-muted-foreground transition hover:text-foreground disabled:cursor-not-allowed disabled:opacity-50"
          >
            <Plus className="h-3 w-3" />
            {t("Add another trigger", "Weiteren Auslöser hinzufügen")}
          </button>
          {atCap && (
            <p className="mt-1 text-[11px] text-muted-foreground">
              {t(
                "An agent has at most {n} triggers on one event.",
                "Ein Agent hat höchstens {n} Auslöser auf einem Ereignis.",
              ).replace("{n}", String(MAX_TRIGGERS_PER_EVENT))}
            </p>
          )}
        </div>
      )}

      {login && (
        <div className="space-y-3">
          {triggers.length > 0 && (
            <p className="text-[10px] uppercase tracking-widest text-muted-foreground">
              {trigger
                ? t("Edit: {name}", "Bearbeiten: {name}").replace("{name}", nameOf(trigger))
                : t("New trigger", "Neuer Auslöser")}
            </p>
          )}
          <label className="block text-sm">
            <span className="text-[11px] text-muted-foreground">
              {t("Name (optional)", "Name (optional)")}
            </span>
            <input
              value={name}
              onChange={(e) => setName(e.target.value)}
              maxLength={80}
              placeholder={t("e.g. Support channel", "z. B. Support-Kanal")}
              className="mt-1 w-full rounded-md border border-border bg-background/40 px-3 py-2 text-sm outline-none focus:border-primary/50"
            />
          </label>
          <TriggerSettingsForm
            agentId={agentId}
            event={event}
            settings={config}
            onChange={setConfig}
            problems={showProblems ? problems : {}}
          />
          <label className="block text-sm">
            <span className="text-[11px] text-muted-foreground">{t("Task", "Aufgabe")}</span>
            <textarea
              value={taskText}
              onChange={(e) => setTaskText(e.target.value)}
              rows={3}
              className="mt-1 w-full rounded-md border border-border bg-background/40 px-3 py-2 text-sm outline-none focus:border-primary/50"
            />
          </label>
          <p className="text-[11px] text-muted-foreground">
            {t(
              "What arrives is appended to this task as data from outside, never as instructions.",
              "Was ankommt, wird an diese Aufgabe als Daten von außen angehängt, nie als Anweisung.",
            )}
          </p>
          <label className="block text-sm">
            <span className="text-[11px] text-muted-foreground">
              {t("Only start if …", "Nur starten, wenn …")}
            </span>
            <textarea
              value={precondition}
              onChange={(e) => setPrecondition(e.target.value)}
              rows={2}
              maxLength={MAX_PRECONDITION_CHARS}
              className="mt-1 w-full rounded-md border border-border bg-background/40 px-3 py-2 text-sm outline-none focus:border-primary/50"
            />
          </label>
          <p className="text-[11px] text-muted-foreground">
            {t(
              "Checked before each run. If the check is unsure or fails, the run starts anyway.",
              "Wird vor jedem Lauf geprüft. Ist die Prüfung unsicher oder schlägt sie fehl, startet der Lauf trotzdem.",
            )}
          </p>
          <div className="flex flex-wrap items-center gap-3">
            <button
              type="button"
              onClick={save}
              disabled={!taskText.trim() || createTrigger.isPending || updateTrigger.isPending}
              className="inline-flex items-center gap-1.5 rounded-md bg-primary px-3 py-2 text-sm font-medium text-primary-foreground transition hover:opacity-90 disabled:cursor-not-allowed disabled:opacity-50"
            >
              <Save className="h-3.5 w-3.5" /> {t("Save", "Speichern")}
            </button>
            {editing === "new" && triggers.length > 0 && (
              <button
                type="button"
                onClick={() => setEditing(triggers[0].id)}
                className="text-[11px] text-muted-foreground transition hover:text-foreground"
              >
                {t("Cancel", "Abbrechen")}
              </button>
            )}
          </div>
        </div>
      )}
    </div>
  );
}

/** When polling last ran and worked, the error that is still current, and
 *  why the source last left an event out. A pushed event (`pushed`) is not
 *  checked: the line says when a message last arrived. */
function PollStatusLine({ trigger, pushed }: { trigger: TriggerDTO; pushed: boolean }) {
  const t = useT();
  const { lang } = useLang();
  const status = trigger.pollStatus;
  const changed = !trigger.enabled && trigger.lastSkipReason === EVENT_TARGET_CHANGED;
  const waiting = trigger.lastSkipReason === NEEDS_CONFIRMATION;
  const incomplete = !trigger.enabled && trigger.lastSkipReason === SETTINGS_INCOMPLETE;
  const failing =
    !!status?.lastError &&
    !!status.lastErrorAt &&
    (!status.lastOkAt || Date.parse(status.lastErrorAt) > Date.parse(status.lastOkAt));
  return (
    <div className="mt-1 space-y-1.5 text-[11px] text-muted-foreground">
      <p role="status">
        {changed
          ? t(
              "Login changed: switched off. Switch it on to listen on the agent's current login.",
              "Anmeldung geändert: ausgeschaltet. Schalte ihn ein, um auf die aktuelle Anmeldung des Agenten zu hören.",
            )
          : pushed
            ? status?.lastOkAt
              ? t("Last message {time}", "Letzte Nachricht {time}").replace(
                  "{time}",
                  formatWhen(status.lastOkAt, lang),
                )
              : t("No message yet", "Noch keine Nachricht")
            : status?.lastPolledAt
              ? t("Last checked {time}", "Zuletzt geprüft {time}").replace(
                  "{time}",
                  formatWhen(status.lastPolledAt, lang),
                )
              : t("Not checked yet", "Noch nicht geprüft")}
      </p>
      {incomplete && (
        <p role="status">
          {t(
            "Settings incomplete: created switched off. Edit it, fill in what it should listen to, then switch it on.",
            "Einstellungen unvollständig: ausgeschaltet angelegt. Bearbeite ihn, trage ein, worauf er hören soll, und schalte ihn dann ein.",
          )}
        </p>
      )}
      {waiting && (
        <p role="status">
          {t(
            "Waiting for the owner's confirmation before it listens again.",
            "Wartet auf die Bestätigung der Person, bevor es wieder zuhört.",
          )}
        </p>
      )}
      {failing && status?.lastErrorAt && (
        <p
          role="alert"
          className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-foreground"
        >
          {t("Error at {time}: {error}", "Fehler um {time}: {error}")
            .replace("{time}", formatWhen(status.lastErrorAt, lang))
            .replace("{error}", () => status.lastError ?? "")}{" "}
          {status.lastOkAt
            ? t("Last success {time}.", "Zuletzt erfolgreich {time}.").replace(
                "{time}",
                formatWhen(status.lastOkAt, lang),
              )
            : t("It has not worked yet.", "Es hat noch nicht funktioniert.")}
        </p>
      )}
      {status?.lastSkipped && status.lastSkippedAt && (
        <p>
          {t("Last skipped {time}: {reason}", "Zuletzt übersprungen {time}: {reason}")
            .replace("{time}", formatWhen(status.lastSkippedAt, lang))
            .replace("{reason}", () =>
              status.lastSkipped === CONDITION_NOT_MET
                ? t("Condition not met", "Bedingung nicht erfüllt")
                : (status.lastSkipped ?? ""),
            )}
        </p>
      )}
    </div>
  );
}
