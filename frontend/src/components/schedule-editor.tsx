// An agent's schedule on its page: a preset, or an exact cron built with
// CronBuilder and saved as the agent's one cron trigger, read in the zone
// picked here (a new schedule starts in the organisation's; one saved before
// triggers carried a zone fires in UTC and shows UTC until someone changes it).
// The card also carries the trigger's task text -- the instruction every
// scheduled run is handed -- because that is the half of a schedule a person
// otherwise cannot read: the cron says when, the task text says what.
import { useEffect, useState } from "react";
import { Save, Trash2 } from "lucide-react";
import { toast } from "sonner";
import { Link } from "@tanstack/react-router";

import { fill } from "@/components/connections/texts";
import { TriggerOwner } from "@/components/connections/trigger-owner";
import { CronBuilder } from "@/components/cron-builder";
import { TriggerAlsoRunsDialog } from "@/components/trigger-also-runs-dialog";
import { Switch } from "@/components/ui/switch";
import {
  useAgentTriggers,
  useCreateAgentTrigger,
  useDeleteAgentTrigger,
  useUpdateAgentTrigger,
} from "@/lib/hooks";
import { useT } from "@/lib/i18n";
import { scheduleZone, useOrgTimezone, useOrgTimezoneIsUnset } from "@/lib/timezones";
import { cn } from "@/lib/utils";
import { webhookLabels } from "@/lib/webhook-labels";

type TriggerMode = "continuous" | "24-7" | "schedule" | "on-demand" | "custom";

// "schedule" (free-text "Weekly schedule") dropped from the preset list --
// Custom cron already covers everything it could express, so it was a
// redundant option. `detectTriggerMode` below still falls back to it for
// an agent whose `agent.schedule` already holds an old free-text value, so
// that legacy data keeps rendering rather than being reinterpreted as cron.
const TRIGGER_PRESETS: { id: TriggerMode; label: string; example: string }[] = [
  { id: "continuous", label: "Continuous", example: "Continuous" },
  { id: "24-7", label: "24/7", example: "24/7" },
  { id: "on-demand", label: "On-Demand", example: "On-Demand" },
  { id: "custom", label: "Time scheduled", example: "0 */2 * * *" },
];

function presetLabel(id: TriggerMode, label: string, t: (en: string, de?: string) => string) {
  if (id === "continuous") return t("Continuous", "Dauerhaft");
  if (id === "on-demand") return t("On-Demand", "Auf Abruf");
  if (id === "custom") return t("Time scheduled", "Nach Zeitplan");
  return label;
}

function detectTriggerMode(value: string): TriggerMode {
  const v = value.trim().toLowerCase();
  if (v === "continuous") return "continuous";
  if (v === "24/7") return "24-7";
  if (v === "on-demand") return "on-demand";
  if (/^[0-9*/,\-\s]+$/.test(v)) return "custom";
  return "schedule";
}

export function ScheduleEditor({
  initial,
  agentName,
  agentId,
  mayManage = true,
}: {
  initial: string;
  agentName: string;
  agentId: string;
  mayManage?: boolean;
}) {
  const t = useT();
  const { data: triggers } = useAgentTriggers(agentId);
  const cronTrigger = triggers?.find((tr) => tr.kind === "cron");
  const webhooksOn = webhookLabels((triggers ?? []).filter((tr) => tr.kind === "webhook")).filter(
    ({ webhook }) => webhook.enabled,
  );
  // A new schedule next to webhooks that are on asks whether they stay.
  const [ask, setAsk] = useState<"create" | "enable" | null>(null);
  const createTrigger = useCreateAgentTrigger();
  const updateTrigger = useUpdateAgentTrigger();
  const deleteTrigger = useDeleteAgentTrigger();
  const [mode, setMode] = useState<TriggerMode>(() => detectTriggerMode(initial));
  const [value, setValue] = useState<string>(initial);
  // The task every run of this schedule is handed. Seeded from the saved
  // trigger, like the cron string below, so a trigger made elsewhere (the
  // Copilot, the API) shows its real instruction instead of a placeholder.
  // A new schedule starts on the same placeholder a manual run uses, so a
  // schedule created here still yields a titled task on the board.
  const [task, setTask] = useState<string>(
    cronTrigger?.taskText ?? `Scheduled run for ${agentName}`,
  );
  const savedTask = cronTrigger?.taskText;
  const orgTimezone = useOrgTimezone();
  const orgZoneUnset = useOrgTimezoneIsUnset();
  // The zone the schedule is read in: the saved trigger's (none = UTC), or
  // the organisation's for a new one. `null` until the person picks one.
  const [pickedZone, setPickedZone] = useState<string | null>(null);
  const timezone = pickedZone ?? (cronTrigger ? scheduleZone(cronTrigger.timezone) : orgTimezone);

  useEffect(() => {
    if (cronTrigger?.cronExpression) {
      setMode("custom");
      setValue(cronTrigger.cronExpression);
    }
  }, [cronTrigger?.cronExpression]);

  useEffect(() => {
    if (savedTask !== undefined) setTask(savedTask);
  }, [savedTask]);

  function pickMode(next: TriggerMode) {
    setMode(next);
    const preset = TRIGGER_PRESETS.find((p) => p.id === next)!;
    if (next !== "schedule" && next !== "custom") {
      setValue(preset.example);
    }
    if (next === "custom") {
      // Seed a valid cron if the current value is not one.
      const isCron = /^[0-9*/,\-\s]+$/.test(value.trim());
      if (!isCron) setValue("0 9 * * 1-5");
    }
  }

  function save() {
    if (!mayManage) return;
    // The server's own reason (a 422 for an unreadable cron, a 502 when a
    // deploy replaced the backend mid-request) is what tells a person whether
    // to retry or to fix the expression, so it goes into the toast.
    const onFailed = (error: unknown) =>
      toast.error(t("Couldn't update schedule", "Zeitplan konnte nicht aktualisiert werden"), {
        description: error instanceof Error ? error.message : String(error),
      });
    // Only "custom" mode produces a real cron string (via CronBuilder); the
    // other presets are display-only and never touch the backend.
    if (mode !== "custom") {
      const onDone = () =>
        toast.success(t("Schedule updated", "Zeitplan aktualisiert"), {
          description: `${agentName} · ${value || TRIGGER_PRESETS.find((p) => p.id === mode)?.example || mode}`,
        });
      if (cronTrigger) {
        deleteTrigger.mutate(
          { agentId, triggerId: cronTrigger.id },
          { onSuccess: onDone, onError: onFailed },
        );
      } else {
        onDone();
      }
      return;
    }
    const onSaved = () =>
      toast.success(t("Schedule updated", "Zeitplan aktualisiert"), {
        description: `${agentName} · ${value} (${timezone})`,
      });
    if (cronTrigger) {
      updateTrigger.mutate(
        {
          agentId,
          triggerId: cronTrigger.id,
          cronExpression: value,
          timezone,
          taskText: task.trim(),
        },
        { onSuccess: onSaved, onError: onFailed },
      );
    } else if (webhooksOn.length > 0) {
      setAsk("create");
    } else {
      createCron(onSaved, onFailed);
    }
  }

  function createCron(onSaved: () => void, onFailed: (error: unknown) => void) {
    createTrigger.mutate(
      { agentId, cronExpression: value, timezone, taskText: task.trim() },
      { onSuccess: onSaved, onError: onFailed },
    );
  }

  /** One after the other, then `done`: not while one is still on. */
  function switchOffWebhooks(done: () => void) {
    const next = (i: number) => {
      if (i === webhooksOn.length) return done();
      const { webhook, label } = webhooksOn[i];
      updateTrigger.mutate(
        { agentId, triggerId: webhook.id, enabled: false },
        {
          onSuccess: () => next(i + 1),
          onError: (error: unknown) => {
            const failed = t(
              "Couldn't switch the webhook off",
              "Webhook konnte nicht abgeschaltet werden",
            );
            toast.error(webhooksOn.length > 1 ? `${failed}: ${label}` : failed, {
              description: error instanceof Error ? error.message : String(error),
            });
          },
        },
      );
    };
    next(0);
  }

  function answer(disableWebhooks: boolean) {
    const what = ask;
    setAsk(null);
    if (!mayManage || !what) return;
    if (what === "enable") {
      if (!cronTrigger) return;
      const enableCron = () =>
        updateTrigger.mutate(
          { agentId, triggerId: cronTrigger.id, enabled: true },
          {
            onError: (error: unknown) =>
              toast.error(
                t("Couldn't switch the schedule on", "Zeitplan konnte nicht eingeschaltet werden"),
                { description: error instanceof Error ? error.message : String(error) },
              ),
          },
        );
      if (disableWebhooks) switchOffWebhooks(enableCron);
      else enableCron();
      return;
    }
    const onFailed = (error: unknown) =>
      toast.error(t("Couldn't update schedule", "Zeitplan konnte nicht aktualisiert werden"), {
        description: error instanceof Error ? error.message : String(error),
      });
    const onSaved = () =>
      toast.success(t("Schedule updated", "Zeitplan aktualisiert"), {
        description: `${agentName} · ${value} (${timezone})`,
      });
    const create = () => createCron(onSaved, onFailed);
    if (disableWebhooks) switchOffWebhooks(create);
    else create();
  }

  function removeSchedule() {
    if (!cronTrigger || !mayManage) return;
    deleteTrigger.mutate(
      { agentId, triggerId: cronTrigger.id },
      {
        onSuccess: () => toast.success(t("Schedule removed", "Zeitplan entfernt")),
        onError: () =>
          toast.error(t("Couldn't remove schedule", "Zeitplan konnte nicht entfernt werden")),
      },
    );
  }

  const showTextInput = mode === "schedule" || mode === "custom";
  // A blank task text would give the run's task row an empty title (the title
  // is the task text, truncated), so the work disappears from the board.
  const blankTask = showTextInput && task.trim() === "";

  return (
    <fieldset disabled={!mayManage} className="mt-4 min-w-0 space-y-3 border-0 p-0">
      <div className="flex flex-wrap gap-1.5">
        {TRIGGER_PRESETS.map((p) => {
          const active = p.id === mode;
          return (
            <button
              key={p.id}
              type="button"
              onClick={() => pickMode(p.id)}
              className={cn(
                "rounded-full border px-2.5 py-1 text-[11px] transition",
                active
                  ? "border-primary/60 bg-primary/15 text-primary"
                  : "border-border bg-background/40 text-muted-foreground hover:text-foreground",
              )}
            >
              {presetLabel(p.id, p.label, t)}
            </button>
          );
        })}
      </div>
      {showTextInput ? (
        mode === "custom" ? (
          <>
            <label className="block">
              <span className="text-[10px] uppercase tracking-widest text-muted-foreground">
                {t("Task for each run", "Aufgabe für jeden Lauf")}
              </span>
              <textarea
                value={task}
                onChange={(e) => setTask(e.target.value)}
                rows={3}
                placeholder={t(
                  "What the agent is told to do on every scheduled run — its standing Instructions always apply on top of this.",
                  "Was dem Agenten bei jedem geplanten Lauf aufgetragen wird — seine dauerhaften Anweisungen gelten zusätzlich.",
                )}
                className="mt-1 w-full resize-y rounded-md border border-border bg-background/40 px-3 py-2 text-sm outline-none focus:border-primary/50"
              />
              {blankTask && (
                <p className="mt-1 text-[11px] text-[color:var(--status-warning)]">
                  {t(
                    "Without a task, the runs this schedule starts have nothing to work on and no title on the board.",
                    "Ohne Aufgabe haben die von diesem Zeitplan gestarteten Läufe nichts zu tun und keinen Titel auf der Tafel.",
                  )}
                </p>
              )}
            </label>
            <CronBuilder
              initial={value}
              onChange={setValue}
              onSave={save}
              saveLabel={t("Save", "Speichern")}
              timezone={timezone}
              onTimezoneChange={setPickedZone}
            />
            {orgZoneUnset && (
              <p className="mt-1.5 text-[11px] text-muted-foreground">
                {t("Organisation timezone is UTC — ", "Die Zeitzone der Organisation ist UTC — ")}
                <Link to="/settings" hash="organization" className="underline">
                  {t("set it in settings", "in den Einstellungen festlegen")}
                </Link>
              </p>
            )}
          </>
        ) : (
          <div className="flex flex-wrap items-center gap-2">
            <input
              value={value}
              onChange={(e) => setValue(e.target.value)}
              placeholder="z. B. Mon–Fri, 09:00–17:00"
              className="min-w-0 flex-1 rounded-md border border-border bg-background/40 px-3 py-2 text-sm outline-none focus:border-primary/50"
            />
            <button
              type="button"
              onClick={save}
              className="inline-flex shrink-0 items-center gap-1.5 rounded-md bg-primary px-3 py-2 text-sm font-medium text-primary-foreground transition hover:opacity-90"
            >
              <Save className="h-3.5 w-3.5" /> {t("Save", "Speichern")}
            </button>
          </div>
        )
      ) : (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border bg-background/30 px-3 py-2 text-sm">
          <span className="font-mono text-xs text-muted-foreground">{value}</span>
          <button
            type="button"
            onClick={save}
            className="inline-flex shrink-0 items-center gap-1.5 rounded-md bg-primary px-3 py-2 text-xs font-medium text-primary-foreground transition hover:opacity-90"
          >
            <Save className="h-3.5 w-3.5" /> {t("Save", "Speichern")}
          </button>
        </div>
      )}
      <p className="text-[11px] text-muted-foreground">
        {t(
          "Pick a preset or define an exact schedule / cron expression.",
          "Wähle einen Preset oder definiere einen exakten Zeitplan / Cron-Ausdruck.",
        )}
      </p>
      {cronTrigger && (
        <div className="flex flex-wrap items-center gap-3">
          <label className="inline-flex items-center gap-2 text-[11px] text-muted-foreground">
            <Switch
              checked={cronTrigger.enabled}
              disabled={updateTrigger.isPending}
              aria-label={t("Schedule active", "Zeitplan aktiv")}
              onCheckedChange={(enabled) =>
                enabled && webhooksOn.length > 0
                  ? setAsk("enable")
                  : updateTrigger.mutate({ agentId, triggerId: cronTrigger.id, enabled })
              }
            />
            {cronTrigger.enabled
              ? t("Schedule is on", "Zeitplan ist an")
              : t("Schedule is off", "Zeitplan ist aus")}
          </label>
          <button
            type="button"
            onClick={removeSchedule}
            disabled={deleteTrigger.isPending}
            className="inline-flex items-center gap-1 text-[11px] text-muted-foreground transition hover:text-foreground disabled:opacity-50"
          >
            <Trash2 className="h-3 w-3" />
            {t("Remove schedule", "Zeitplan entfernen")}
          </button>
        </div>
      )}
      {cronTrigger && <TriggerOwner agentId={agentId} trigger={cronTrigger} />}
      <TriggerAlsoRunsDialog
        open={ask !== null}
        message={
          webhooksOn.length > 1
            ? fill(
                t(
                  "This agent also starts by webhook: {names}. Keep them all or switch them all off?",
                  "Dieser Agent startet auch per Webhook: {names}. Alle behalten oder alle abschalten?",
                ),
                { names: webhooksOn.map(({ label }) => label).join(", ") },
              )
            : t(
                "This agent also starts by webhook. Keep the webhook or switch it off?",
                "Dieser Agent startet auch per Webhook. Webhook behalten oder abschalten?",
              )
        }
        disableLabel={
          webhooksOn.length > 1
            ? t("Switch all webhooks off", "Alle Webhooks abschalten")
            : t("Switch webhook off", "Webhook abschalten")
        }
        keepLabel={webhooksOn.length > 1 ? t("Keep all", "Alle behalten") : undefined}
        onDisable={() => answer(true)}
        onKeep={() => answer(false)}
        onDismiss={() => setAsk(null)}
      />
    </fieldset>
  );
}
