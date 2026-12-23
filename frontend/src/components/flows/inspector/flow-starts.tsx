// The flow panel's "Starts" section: what starts the flow besides a person.
// Each trigger shows whether it is on, when it last started a run and why it
// last did not; "Add trigger" offers a schedule, a webhook, a capa's event
// (heard through one of the flow's agents that has a login for the capa), or
// another agent run or flow finishing. Every kind can put parts of its event
// into start fields. A flow only takes triggers once it is published; each
// starts the flow as the person who set it up.

import { Check, Copy, Pencil, Plus, RefreshCw, Trash2, Zap } from "lucide-react";
import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { toast } from "sonner";

import { CronBuilder } from "@/components/cron-builder";
import { FIELD, HINT } from "@/components/flows/inspector/fields";
import { StartDataEditor } from "@/components/flows/inspector/start-data-editor";
import {
  initialSettings,
  settingProblems,
  TriggerSettingsForm,
  type TriggerSettings,
} from "@/components/trigger-settings";
import { Switch } from "@/components/ui/switch";
import { WebhookMessagesSwitch } from "@/components/webhook-messages-switch";
import { describeSchedule } from "@/lib/describe-cron";
import {
  AGENT_RUN_FINISHED,
  choiceLabel,
  choiceOf,
  CORE_SOURCE,
  editChange,
  FLOW_RUN_FINISHED,
  skipReasonLabel,
  useCreateFlowTrigger,
  useDeleteFlowTrigger,
  useFlowTriggerEvents,
  useFlowTriggerListeners,
  useFlowTriggers,
  useFlowTriggerSourceAgents,
  useRotateFlowTriggerWebhook,
  useUpdateFlowTrigger,
  type FlowTriggerChange,
  type FlowTriggerChoice,
  type FlowTriggerDTO,
  type NewFlowTrigger,
  type StartDataMapping,
  type TriggerLogin,
} from "@/lib/flow-triggers";
import { useAgentToolAccess } from "@/lib/connections";
import { useFlows, type TriggerEventDTO, type TriggerSettingValue } from "@/lib/hooks";
import { resolveTranslation, useLang, useT } from "@/lib/i18n";
import { useOrgTimezone } from "@/lib/timezones";
import { cn } from "@/lib/utils";
import { webhookLabels } from "@/lib/webhook-labels";

const CHOICES: FlowTriggerChoice[] = ["cron", "webhook", "capa", "agent_run", "flow_run"];
const EMPTY_START: StartDataMapping = { map: {}, fixed: {} };
const BUTTON =
  "inline-flex items-center gap-1 rounded-md border border-border px-2 py-0.5 text-[11px] transition hover:bg-muted/40 disabled:opacity-50";
const PRIMARY =
  "inline-flex items-center gap-1 rounded-md bg-primary px-2.5 py-1 text-xs font-medium text-primary-foreground disabled:opacity-50";

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function useWhen() {
  const { lang } = useLang();
  return (iso: string) =>
    new Date(iso).toLocaleString(lang === "de" ? "de-DE" : "en-GB", {
      dateStyle: "short",
      timeStyle: "short",
    });
}

/** `flowId` is the flow's; `published` whether it has a published version.
 *  Without both, nothing can start it yet. `mayManage`: `mayManageTriggers`:
 *  the reader may set up the flow's triggers (`FlowListDTO.mayManageTriggers`):
 *  the flow toggle in its department, or `flow:manage` and `trigger:manage`
 *  tenant-wide. */
export function FlowStarts({
  flowId,
  published,
  mayManageTriggers = false,
}: {
  flowId: string | null;
  published: boolean;
  mayManageTriggers?: boolean;
}) {
  const t = useT();
  const canWrite = mayManageTriggers;
  const live = !!flowId && published;
  const { data: triggers } = useFlowTriggers(flowId, live);
  const webhookNames = new Map(
    webhookLabels(
      (Array.isArray(triggers) ? triggers : []).filter((one) => one.kind === "webhook"),
    ).map(({ webhook, label }) => [webhook.id, label]),
  );
  const [adding, setAdding] = useState(false);
  const [revealed, setRevealed] = useState<string | null>(null);
  return (
    <section
      data-field-key="starts"
      aria-labelledby="flow-starts-title"
      className="grid gap-2 border-t border-border pt-3"
    >
      <h3 id="flow-starts-title" className="flex items-center gap-1.5 text-xs font-medium">
        <Zap className="h-3.5 w-3.5 text-primary" aria-hidden />
        {t("Starts", "Startet durch")}
      </h3>
      <p className={HINT}>
        {t(
          "By hand or through the API, and by the triggers below. Each starts the flow as the person who set it up.",
          "Von Hand oder per API und durch die Auslöser unten. Jeder startet den Flow als die Person, die ihn eingerichtet hat.",
        )}
      </p>
      {!live && (
        <p
          role="note"
          className="rounded-md border border-border bg-muted/30 px-2 py-1.5 text-[11px]"
        >
          {t(
            "Publish the flow first: triggers start its published version.",
            "Veröffentliche den Flow zuerst: Auslöser starten seine veröffentlichte Version.",
          )}
        </p>
      )}
      {live && (
        <>
          {Array.isArray(triggers) && triggers.length > 0 && (
            <ul aria-label={t("Triggers", "Auslöser")} className="grid gap-1.5">
              {triggers.map((trigger) => (
                <TriggerRow
                  key={trigger.id}
                  flowId={flowId}
                  trigger={trigger}
                  webhookName={webhookNames.get(trigger.id)}
                  canWrite={canWrite}
                  onRevealed={setRevealed}
                  urlShown={revealed !== null}
                />
              ))}
            </ul>
          )}
          {revealed && <WebhookReveal url={revealed} onDone={() => setRevealed(null)} />}
          {canWrite &&
            (adding ? (
              <AddTrigger
                flowId={flowId}
                onCancel={() => setAdding(false)}
                onAdded={(made) => {
                  setAdding(false);
                  if (made.webhookUrl) setRevealed(made.webhookUrl);
                }}
              />
            ) : (
              <button
                type="button"
                onClick={() => setAdding(true)}
                className={cn(BUTTON, "self-start")}
              >
                <Plus className="h-3 w-3" aria-hidden /> {t("Add trigger", "Auslöser hinzufügen")}
              </button>
            ))}
        </>
      )}
      {!live && canWrite && (
        <button type="button" disabled className={cn(BUTTON, "self-start")}>
          <Plus className="h-3 w-3" aria-hidden /> {t("Add trigger", "Auslöser hinzufügen")}
        </button>
      )}
    </section>
  );
}

/** A webhook's URL, shown once: copy it now; a retry with the same
 *  `Idempotency-Key` header starts no second run. */
function WebhookReveal({ url, onDone }: { url: string; onDone: () => void }) {
  const t = useT();
  const [copied, setCopied] = useState(false);
  return (
    <div
      role="region"
      aria-label={t("Webhook URL", "Webhook-URL")}
      className="grid gap-1.5 rounded-md border border-primary/40 bg-primary/5 p-2"
    >
      <span className="text-[11px] font-medium">
        {t(
          "Copy the URL now: it is shown only once.",
          "Kopiere die URL jetzt: Sie wird nur einmal angezeigt.",
        )}
      </span>
      <div className="flex min-w-0 items-center gap-1">
        <input
          readOnly
          aria-label={t("Webhook URL", "Webhook-URL")}
          value={url}
          onFocus={(e) => e.currentTarget.select()}
          className={`${FIELD} min-w-0 flex-1 px-2 py-1 font-mono text-[11px]`}
        />
        <button
          type="button"
          onClick={() => {
            void navigator.clipboard?.writeText(url).then(() => setCopied(true));
          }}
          className={BUTTON}
        >
          {copied ? (
            <Check className="h-3 w-3" aria-hidden />
          ) : (
            <Copy className="h-3 w-3" aria-hidden />
          )}
          {copied ? t("Copied", "Kopiert") : t("Copy", "Kopieren")}
        </button>
      </div>
      <span className={HINT}>
        {t(
          "POST JSON to it; the body arrives as {{event.…}}. Send an Idempotency-Key header so a retry starts no second run.",
          "Sende JSON per POST; der Inhalt kommt als {{event.…}} an. Schick einen Idempotency-Key-Header mit, damit ein erneuter Versuch keinen zweiten Run startet.",
        )}
      </span>
      <button type="button" onClick={onDone} className={cn(BUTTON, "self-start")}>
        {t("Done", "Fertig")}
      </button>
    </div>
  );
}

function useEventLabel() {
  const { lang } = useLang();
  return (event: TriggerEventDTO) => {
    const name =
      resolveTranslation(event.editorLabel, event.editorLabelTranslations, lang) ||
      resolveTranslation(event.label, event.labelTranslations, lang);
    const source = resolveTranslation(event.sourceLabel, event.sourceLabelTranslations, lang);
    return source ? `${source}: ${name}` : name;
  };
}

/** What a trigger listens on, in a line. */
function useTriggerDetail() {
  const t = useT();
  return (trigger: FlowTriggerDTO): string => {
    switch (choiceOf(trigger)) {
      case "cron":
        return trigger.cronExpression
          ? describeSchedule(trigger.cronExpression, trigger.timezone, t)
          : "";
      case "webhook":
        return t("A secret URL", "Eine geheime URL");
      case "capa":
        return t(
          `${trigger.eventSource}/${trigger.eventType}, heard by ${trigger.listeningAgentName ?? "?"}`,
          `${trigger.eventSource}/${trigger.eventType}, gehört von ${trigger.listeningAgentName ?? "?"}`,
        );
      case "agent_run": {
        const who = trigger.source?.name;
        const outcome = trigger.eventConfig.outcome;
        if (outcome === "completed")
          return t(
            `When ${who ?? "an agent"} completes a run`,
            `Wenn ${who ?? "ein Agent"} einen Run abschließt`,
          );
        if (outcome === "failed")
          return t(
            `When ${who ?? "an agent"} fails a run`,
            `Wenn bei ${who ?? "einem Agent"} ein Run fehlschlägt`,
          );
        return t(
          `When ${who ?? "an agent"} finishes a run`,
          `Wenn ${who ?? "ein Agent"} einen Run beendet`,
        );
      }
      case "flow_run": {
        const which = trigger.source?.name;
        const status = trigger.eventConfig.status;
        const condition =
          typeof trigger.eventConfig.condition === "string" ? trigger.eventConfig.condition : "";
        const base =
          status === "completed"
            ? t(
                `When ${which ?? "a flow"} completes`,
                `Wenn ${which ?? "ein Flow"} abgeschlossen wird`,
              )
            : status === "failed"
              ? t(`When ${which ?? "a flow"} fails`, `Wenn ${which ?? "ein Flow"} fehlschlägt`)
              : status === "rejected"
                ? t(
                    `When ${which ?? "a flow"} is rejected`,
                    `Wenn ${which ?? "ein Flow"} abgelehnt wird`,
                  )
                : t(`When ${which ?? "a flow"} finishes`, `Wenn ${which ?? "ein Flow"} endet`);
        return condition ? `${base}${t(`, if ${condition}`, `, falls ${condition}`)}` : base;
      }
    }
  };
}

function StatusBadge({ trigger }: { trigger: FlowTriggerDTO }) {
  const t = useT();
  const [label, tone] =
    trigger.status === "active"
      ? [t("On", "An"), "var(--status-success)"]
      : trigger.status === "paused"
        ? [t("Paused", "Pausiert"), "var(--status-warning)"]
        : [t("Off", "Aus"), "var(--muted-foreground)"];
  return (
    <span
      className="shrink-0 rounded-full border px-1.5 text-[10px]"
      style={{ color: tone, borderColor: `color-mix(in oklab, ${tone} 40%, transparent)` }}
    >
      {label}
    </span>
  );
}

function TriggerRow({
  flowId,
  trigger,
  webhookName,
  canWrite,
  onRevealed,
  urlShown,
}: {
  flowId: string;
  trigger: FlowTriggerDTO;
  /** A webhook's label among the flow's webhooks (`webhookLabels`). */
  webhookName?: string;
  canWrite: boolean;
  onRevealed: (url: string) => void;
  urlShown: boolean;
}) {
  const t = useT();
  const when = useWhen();
  const detail = useTriggerDetail();
  const update = useUpdateFlowTrigger(flowId);
  const remove = useDeleteFlowTrigger(flowId);
  const rotate = useRotateFlowTriggerWebhook(flowId);
  const [editing, setEditing] = useState(false);
  // Why the server refused the last save, shown in the edit form.
  const [refusal, setRefusal] = useState<string | null>(null);
  const choice = choiceOf(trigger);
  const label = webhookName ?? (trigger.name || choiceLabel(choice, t));
  const fail = (what: string) => (error: unknown) =>
    toast.error(what, { description: errorText(error) });
  return (
    <li className="grid gap-1 rounded-md border border-border p-2" data-testid="flow-trigger">
      <div className="flex min-w-0 items-center gap-2">
        <span className="min-w-0 flex-1">
          <span className="block truncate text-xs font-medium">{label}</span>
          <span className="block truncate text-[11px] text-muted-foreground">
            {detail(trigger)}
          </span>
        </span>
        <StatusBadge trigger={trigger} />
        <Switch
          aria-label={t(`${label}: on`, `${label}: an`)}
          checked={trigger.enabled}
          disabled={!canWrite || update.isPending}
          onCheckedChange={(enabled) =>
            update.mutate(
              { id: trigger.id, enabled },
              {
                onError: fail(
                  t(
                    "Could not switch the trigger",
                    "Der Auslöser konnte nicht umgeschaltet werden",
                  ),
                ),
              },
            )
          }
        />
      </div>
      {trigger.kind === "webhook" && !urlShown && (
        <span className={HINT}>{t("Get a URL with New URL", "Hol dir eine URL mit Neue URL")}</span>
      )}
      {trigger.kind === "webhook" && (
        <WebhookMessagesSwitch
          checked={!!trigger.carriesMessages}
          trigger={trigger}
          disabled={!canWrite || update.isPending}
          onChange={(carriesMessages) =>
            update.mutate(
              { id: trigger.id, carriesMessages },
              {
                onError: fail(
                  t("Could not save the trigger", "Der Auslöser konnte nicht gespeichert werden"),
                ),
              },
            )
          }
        />
      )}
      <span className={HINT}>
        {trigger.lastRunAt
          ? t(
              `Last started a run ${when(trigger.lastRunAt)}`,
              `Zuletzt gestartet ${when(trigger.lastRunAt)}`,
            )
          : t("Has not started a run yet", "Hat noch keinen Run gestartet")}
      </span>
      {trigger.lastSkipReason && (
        <span className="text-[11px] text-[color:var(--status-warning)]">
          {trigger.status === "paused"
            ? t("Paused: ", "Pausiert: ")
            : t("Last skipped: ", "Zuletzt übersprungen: ")}
          {skipReasonLabel(trigger.lastSkipReason, t)}
        </span>
      )}
      {canWrite && (
        <div className="flex flex-wrap gap-1">
          <button
            type="button"
            className={BUTTON}
            onClick={() => {
              setEditing((e) => !e);
              setRefusal(null);
            }}
            aria-expanded={editing}
          >
            <Pencil className="h-3 w-3" aria-hidden /> {t("Edit", "Bearbeiten")}
          </button>
          {trigger.kind === "webhook" && (
            <button
              type="button"
              className={BUTTON}
              disabled={rotate.isPending}
              onClick={() =>
                rotate.mutate(trigger.id, {
                  onSuccess: (made) => {
                    if (made.webhookUrl) onRevealed(made.webhookUrl);
                  },
                  onError: fail(
                    t("Could not make a new URL", "Es konnte keine neue URL erstellt werden"),
                  ),
                })
              }
            >
              <RefreshCw className="h-3 w-3" aria-hidden /> {t("New URL", "Neue URL")}
            </button>
          )}
          <button
            type="button"
            className={cn(BUTTON, "hover:text-destructive")}
            disabled={remove.isPending}
            aria-label={t(`Remove ${label}`, `${label} entfernen`)}
            onClick={() =>
              remove.mutate(trigger.id, {
                onError: fail(
                  t("Could not remove the trigger", "Der Auslöser konnte nicht entfernt werden"),
                ),
              })
            }
          >
            <Trash2 className="h-3 w-3" aria-hidden /> {t("Remove", "Entfernen")}
          </button>
        </div>
      )}
      {editing && (
        <EditTrigger
          flowId={flowId}
          trigger={trigger}
          pending={update.isPending}
          refusal={refusal}
          onSave={(change) => {
            setRefusal(null);
            update.mutate(
              { id: trigger.id, ...change },
              {
                onSuccess: () => setEditing(false),
                onError: (error) =>
                  setRefusal(
                    `${t("Could not save the trigger", "Der Auslöser konnte nicht gespeichert werden")}: ${errorText(error)}`,
                  ),
              },
            );
          }}
        />
      )}
    </li>
  );
}

function NameInput({ value, onChange }: { value: string; onChange: (v: string) => void }) {
  const t = useT();
  return (
    <label className="grid gap-1">
      <span className="text-[11px]">{t("Name (optional)", "Name (optional)")}</span>
      <input
        aria-label={t("Trigger name", "Name des Auslösers")}
        value={value}
        maxLength={80}
        onChange={(e) => onChange(e.target.value)}
        className={`${FIELD} px-2 py-1 text-xs`}
      />
    </label>
  );
}

/** The edit form: what "Add trigger" asks for this kind, filled with the
 *  trigger as it is. Its kind and event stay; only what changed is sent. */
function EditTrigger({
  flowId,
  trigger,
  pending,
  refusal,
  onSave,
}: {
  flowId: string;
  trigger: FlowTriggerDTO;
  pending: boolean;
  refusal: string | null;
  onSave: (change: FlowTriggerChange) => void;
}) {
  const t = useT();
  const choice = choiceOf(trigger);
  const [name, setName] = useState(trigger.name ?? "");
  const [startData, setStartData] = useState(trigger.startData);
  const [startOk, setStartOk] = useState(true);
  const [cron, setCron] = useState(trigger.cronExpression ?? "");
  // What the kind's own part of the form makes of the trigger; `ok` false
  // while it cannot be saved.
  const [part, setPart] = useState<KindEdit>({ ok: true });
  const change = editChange(trigger, { name, startData, cron, ...part });
  const blocked = pending || !startOk || !part.ok || Object.keys(change).length === 0;
  const save = () => {
    if (!blocked) onSave(change);
  };
  return (
    <div
      className="grid gap-2 border-t border-border pt-2"
      role="group"
      aria-label={t("Edit trigger", "Auslöser bearbeiten")}
    >
      <p role="note" className={HINT}>
        {choice === "capa"
          ? t(
              "Its kind and event stay: to start on another event, remove it and add a new trigger.",
              "Art und Ereignis bleiben: Für ein anderes Ereignis entferne ihn und füge einen neuen Auslöser hinzu.",
            )
          : t(
              "Its kind stays: for another kind, remove it and add a new trigger.",
              "Die Art bleibt: Für eine andere Art entferne ihn und füge einen neuen Auslöser hinzu.",
            )}
      </p>
      {choice === "capa" && <CapaEventEdit flowId={flowId} trigger={trigger} onChange={setPart} />}
      {choice === "agent_run" && <AgentRunEdit trigger={trigger} onChange={setPart} />}
      {choice === "flow_run" && (
        <FlowRunEdit flowId={flowId} trigger={trigger} onChange={setPart} />
      )}
      <NameInput value={name} onChange={setName} />
      <StartDataEditor
        value={startData}
        onChange={(next, ok) => {
          setStartData(next);
          setStartOk(ok);
        }}
        idPrefix={`start-${trigger.id}`}
      />
      {refusal && (
        <p role="alert" className="text-[11px] text-destructive">
          {refusal}
        </p>
      )}
      {trigger.kind === "cron" ? (
        <CronBuilder
          initial={cron}
          onChange={setCron}
          onSave={save}
          saveLabel={t("Save", "Speichern")}
          timezone={trigger.timezone ?? "UTC"}
        />
      ) : (
        <button
          type="button"
          disabled={blocked}
          onClick={save}
          className={cn(PRIMARY, "self-start")}
        >
          {t("Save", "Speichern")}
        </button>
      )}
    </div>
  );
}

/** What the kind's part of the edit form holds, as `editChange` takes it. */
type KindEdit = {
  ok: boolean;
  eventConfig?: Record<string, TriggerSettingValue>;
  initialConfig?: Record<string, TriggerSettingValue>;
  agentId?: string;
  login?: TriggerLogin | null;
};

/** Reports `edit` to the form whenever it changes. */
function useReport(edit: KindEdit, onChange: (edit: KindEdit) => void) {
  const key = JSON.stringify(edit);
  useEffect(() => {
    onChange(JSON.parse(key) as KindEdit);
  }, [key, onChange]);
}

/** A capa event's listener, the login it listens on and its settings. */
function CapaEventEdit({
  flowId,
  trigger,
  onChange,
}: {
  flowId: string;
  trigger: FlowTriggerDTO;
  onChange: (edit: KindEdit) => void;
}) {
  const t = useT();
  const eventLabel = useEventLabel();
  const { data: events } = useFlowTriggerEvents(flowId);
  const event =
    events?.find((e) => e.source === trigger.eventSource && e.type === trigger.eventType) ?? null;
  const { data: listeners } = useFlowTriggerListeners(
    flowId,
    trigger.eventSource && trigger.eventType
      ? { source: trigger.eventSource, type: trigger.eventType }
      : null,
  );
  const [agentId, setAgentId] = useState(trigger.listeningAgentId ?? "");
  const options = [...(listeners ?? [])];
  if (trigger.listeningAgentId && !options.some((a) => a.id === trigger.listeningAgentId))
    options.unshift({
      id: trigger.listeningAgentId,
      name: trigger.listeningAgentName ?? t("Unknown agent", "Unbekannter Agent"),
    });
  // Only who may change the agent reads its logins; anyone else saves
  // onto the agent's fixed login, which the server picks.
  const { data: access, isError: accessHidden } = useAgentToolAccess(agentId);
  const fixed = event?.toolKey
    ? access?.find(
        (row) =>
          row.toolKey === event.toolKey &&
          row.mode === "fixed" &&
          (!!row.credentialId || !!row.oauthConnectionId),
      )
    : undefined;
  const initialConfig = useMemo(
    () => (event ? initialSettings(event, trigger.eventConfig) : undefined),
    [event, trigger.eventConfig],
  );
  const [settings, setSettings] = useState<TriggerSettings>({});
  const shown = initialConfig ? { ...initialConfig, ...settings } : undefined;
  const problems = event && shown ? settingProblems(event, shown, t) : {};
  // From the event, not the saved login: a trigger whose login was removed
  // still listens on a login, and takes the agent's fixed one on saving.
  const polled = !!event?.polled && !!event.toolKey;
  useReport(
    {
      ok: !!agentId && Object.keys(problems).length === 0,
      eventConfig: event && event.config.length > 0 ? shown : undefined,
      initialConfig,
      agentId,
      login:
        polled && fixed
          ? { credentialId: fixed.credentialId, oauthConnectionId: fixed.oauthConnectionId }
          : null,
    },
    onChange,
  );
  const loginMoved =
    polled &&
    !!fixed &&
    agentId === trigger.listeningAgentId &&
    ((fixed.credentialId ?? null) !== (trigger.eventTargetCredentialId ?? null) ||
      (fixed.oauthConnectionId ?? null) !== (trigger.eventTargetOauthConnectionId ?? null));
  return (
    <>
      <div className="grid gap-0.5">
        <span className="text-[11px]">{t("Event", "Ereignis")}</span>
        <span className="text-xs">
          {event ? eventLabel(event) : `${trigger.eventSource}/${trigger.eventType}`}
        </span>
      </div>
      <Select
        label={t("Listening agent", "Zuhörender Agent")}
        value={agentId}
        onChange={setAgentId}
        options={options.map((a) => ({ value: a.id, label: a.name }))}
      />
      <span className={HINT}>
        {t(
          "The event is read through this agent's login for the capa.",
          "Das Ereignis wird über die Anmeldung dieses Agenten für die Capa gelesen.",
        )}
      </span>
      {polled && (
        <div className="grid gap-0.5" data-testid="trigger-login">
          <span className="text-[11px]">{t("Login", "Anmeldung")}</span>
          <span className="text-xs">
            {fixed
              ? (fixed.targetLabel ?? fixed.label)
              : accessHidden
                ? t(
                    "Saving listens on the agent's fixed login for the capa.",
                    "Beim Speichern hört er auf die feste Anmeldung des Agenten für die Capa.",
                  )
                : t(
                    "The agent has no fixed login for the capa's tools.",
                    "Der Agent hat keine feste Anmeldung für die Werkzeuge der Capa.",
                  )}
          </span>
          {loginMoved && (
            <span className={HINT}>
              {t(
                "The agent's login changed: saving listens on this one.",
                "Die Anmeldung des Agenten hat sich geändert: Beim Speichern hört er auf diese.",
              )}
            </span>
          )}
        </div>
      )}
      {event && shown && event.config.length > 0 && (
        <TriggerSettingsForm
          agentId={agentId || undefined}
          flowId={flowId}
          event={event}
          settings={shown}
          onChange={setSettings}
          problems={problems}
        />
      )}
    </>
  );
}

const OUTCOMES = (t: (en: string, de: string) => string) => [
  { value: "any", label: t("Completed or failed", "Abgeschlossen oder fehlgeschlagen") },
  { value: "completed", label: t("Completed", "Abgeschlossen") },
  { value: "failed", label: t("Failed", "Fehlgeschlagen") },
];

const STATUSES = (t: (en: string, de: string) => string) => [
  { value: "any", label: t("Any ending", "Jedes Ende") },
  { value: "completed", label: t("Completed", "Abgeschlossen") },
  { value: "failed", label: t("Failed", "Fehlgeschlagen") },
  { value: "rejected", label: t("Rejected", "Abgelehnt") },
];

function configText(value: TriggerSettingValue | undefined, fallback: string): string {
  return typeof value === "string" && value ? value : fallback;
}

/** An agent-run-finished trigger's source agent and outcome. */
function AgentRunEdit({
  trigger,
  onChange,
}: {
  trigger: FlowTriggerDTO;
  onChange: (edit: KindEdit) => void;
}) {
  const t = useT();
  const { data: agents } = useFlowTriggerSourceAgents(true);
  const initialAgent = trigger.source?.id || configText(trigger.eventConfig.source_agent_id, "");
  const initialOutcome = configText(trigger.eventConfig.outcome, "any");
  const [agentId, setAgentId] = useState(initialAgent);
  const [outcome, setOutcome] = useState(initialOutcome);
  const options = (agents ?? []).map((a) => ({ value: a.id, label: a.name }));
  if (initialAgent && !options.some((o) => o.value === initialAgent))
    options.unshift({
      value: initialAgent,
      label: trigger.source?.name ?? t("Unknown agent", "Unbekannter Agent"),
    });
  useReport(
    {
      ok: !!agentId,
      eventConfig: { source_agent_id: agentId, outcome },
      initialConfig: { source_agent_id: initialAgent, outcome: initialOutcome },
    },
    onChange,
  );
  return (
    <>
      <Select label={t("Agent", "Agent")} value={agentId} onChange={setAgentId} options={options} />
      <Select
        label={t("Outcome", "Ergebnis")}
        value={outcome}
        onChange={setOutcome}
        options={OUTCOMES(t)}
      />
    </>
  );
}

/** A flow-finished trigger's source flow, status and condition. */
function FlowRunEdit({
  flowId,
  trigger,
  onChange,
}: {
  flowId: string;
  trigger: FlowTriggerDTO;
  onChange: (edit: KindEdit) => void;
}) {
  const t = useT();
  const { data: flows } = useFlows();
  const initialFlow = trigger.source?.id || configText(trigger.eventConfig.source_flow_id, "");
  const initialStatus = configText(trigger.eventConfig.status, "any");
  const initialCondition = configText(trigger.eventConfig.condition, "");
  const [sourceId, setSourceId] = useState(initialFlow);
  const [status, setStatus] = useState(initialStatus);
  const [condition, setCondition] = useState(initialCondition);
  const options = (flows ?? [])
    .filter((f) => f.id !== flowId)
    .map((f) => ({ value: f.id, label: f.name }));
  if (initialFlow && !options.some((o) => o.value === initialFlow))
    options.unshift({
      value: initialFlow,
      label: trigger.source?.name ?? t("Unknown flow", "Unbekannter Flow"),
    });
  const config = (flow: string, st: string, cond: string) => ({
    source_flow_id: flow,
    status: st,
    ...(cond.trim() ? { condition: cond.trim() } : {}),
  });
  useReport(
    {
      ok: !!sourceId,
      eventConfig: config(sourceId, status, condition),
      initialConfig: config(initialFlow, initialStatus, initialCondition),
    },
    onChange,
  );
  return (
    <>
      <Select label={t("Flow", "Flow")} value={sourceId} onChange={setSourceId} options={options} />
      <Select
        label={t("Status", "Status")}
        value={status}
        onChange={setStatus}
        options={STATUSES(t)}
      />
      <ConditionInput value={condition} onChange={setCondition} />
    </>
  );
}

function ConditionInput({ value, onChange }: { value: string; onChange: (v: string) => void }) {
  const t = useT();
  return (
    <label className="grid gap-1">
      <span className="text-[11px]">{t("Only if (optional)", "Nur wenn (optional)")}</span>
      <input
        aria-label={t("Condition", "Bedingung")}
        value={value}
        placeholder="$.amount > 1000"
        maxLength={500}
        onChange={(e) => onChange(e.target.value)}
        className={`${FIELD} px-2 py-1 font-mono text-[11px]`}
      />
      <span className={HINT}>
        {t(
          "Checked on the finished flow's data, as a stage's condition.",
          "Geprüft an den Daten des beendeten Flows, wie die Bedingung einer Stufe.",
        )}
      </span>
    </label>
  );
}

function AddTrigger({
  flowId,
  onCancel,
  onAdded,
}: {
  flowId: string;
  onCancel: () => void;
  onAdded: (made: FlowTriggerDTO) => void;
}) {
  const t = useT();
  const [choice, setChoice] = useState<FlowTriggerChoice | null>(null);
  const [name, setName] = useState("");
  const [startData, setStartData] = useState<StartDataMapping>(EMPTY_START);
  const [startOk, setStartOk] = useState(true);
  const [carriesMessages, setCarriesMessages] = useState(false);
  const create = useCreateFlowTrigger(flowId);
  // Set at the click, before the mutation's state renders: a double click
  // adds one trigger.
  const sending = useRef(false);
  const pending = create.isPending || !startOk;
  const add = (body: NewFlowTrigger) => {
    if (sending.current || !startOk) return;
    sending.current = true;
    create.mutate(
      { ...body, name: name.trim() || undefined, startData },
      {
        onSettled: () => {
          sending.current = false;
        },
        onSuccess: onAdded,
        onError: (error) =>
          toast.error(
            t("Could not add the trigger", "Der Auslöser konnte nicht hinzugefügt werden"),
            {
              description: errorText(error),
            },
          ),
      },
    );
  };
  const common = (
    <>
      <NameInput value={name} onChange={setName} />
      <StartDataEditor
        value={startData}
        onChange={(next, ok) => {
          setStartData(next);
          setStartOk(ok);
        }}
        idPrefix="start-new"
      />
    </>
  );
  return (
    <div
      className="grid gap-2 rounded-md border border-border p-2"
      role="group"
      aria-label={t("Add trigger", "Auslöser hinzufügen")}
    >
      <fieldset className="grid gap-1">
        <legend className="text-[11px] font-medium">
          {t("What starts the flow?", "Was startet den Flow?")}
        </legend>
        <div
          role="radiogroup"
          aria-label={t("Trigger kind", "Art des Auslösers")}
          className="flex flex-wrap gap-1"
        >
          {CHOICES.map((c) => (
            <button
              key={c}
              type="button"
              role="radio"
              aria-checked={choice === c}
              onClick={() => setChoice(c)}
              className={cn(BUTTON, choice === c && "border-primary/60 bg-primary/10 text-primary")}
            >
              {choiceLabel(c, t)}
            </button>
          ))}
        </div>
      </fieldset>
      {choice === "cron" && <ScheduleForm common={common} pending={pending} onAdd={add} />}
      {choice === "webhook" && (
        <SimpleForm
          common={
            <>
              {common}
              <WebhookMessagesSwitch
                checked={carriesMessages}
                disabled={pending}
                onChange={setCarriesMessages}
              />
            </>
          }
          pending={pending}
          hint={t(
            "You get a secret URL; anyone who has it can start the flow. It is shown once.",
            "Du bekommst eine geheime URL; wer sie hat, kann den Flow starten. Sie wird einmal angezeigt.",
          )}
          onAdd={() => add({ kind: "webhook", carriesMessages })}
        />
      )}
      {choice === "capa" && (
        <CapaEventForm flowId={flowId} common={common} pending={pending} onAdd={add} />
      )}
      {choice === "agent_run" && <AgentRunForm common={common} pending={pending} onAdd={add} />}
      {choice === "flow_run" && (
        <FlowRunForm flowId={flowId} common={common} pending={pending} onAdd={add} />
      )}
      <button type="button" onClick={onCancel} className={cn(BUTTON, "self-start")}>
        {t("Cancel", "Abbrechen")}
      </button>
    </div>
  );
}

type FormProps = { common: ReactNode; pending: boolean; onAdd: (body: NewFlowTrigger) => void };

function AddButton({ disabled, onClick }: { disabled: boolean; onClick: () => void }) {
  const t = useT();
  return (
    <button
      type="button"
      disabled={disabled}
      onClick={onClick}
      className={cn(PRIMARY, "self-start")}
    >
      {t("Add trigger", "Auslöser hinzufügen")}
    </button>
  );
}

function ScheduleForm({ common, pending, onAdd }: FormProps) {
  const t = useT();
  const orgZone = useOrgTimezone();
  const [cron, setCron] = useState("0 9 * * 1-5");
  const [zone, setZone] = useState<string | null>(null);
  const timezone = zone ?? orgZone;
  return (
    <>
      {common}
      <CronBuilder
        initial="0 9 * * 1-5"
        onChange={setCron}
        onSave={() => {
          if (!pending) onAdd({ kind: "cron", cronExpression: cron, timezone });
        }}
        saveLabel={t("Add trigger", "Auslöser hinzufügen")}
        timezone={timezone}
        onTimezoneChange={setZone}
      />
    </>
  );
}

function SimpleForm({
  common,
  pending,
  hint,
  onAdd,
}: {
  common: ReactNode;
  pending: boolean;
  hint: string;
  onAdd: () => void;
}) {
  return (
    <>
      <p className={HINT}>{hint}</p>
      {common}
      <AddButton disabled={pending} onClick={onAdd} />
    </>
  );
}

function Select({
  label,
  value,
  onChange,
  options,
  placeholder,
}: {
  label: string;
  value: string;
  onChange: (v: string) => void;
  options: { value: string; label: string }[];
  placeholder?: string;
}) {
  return (
    <label className="grid gap-1">
      <span className="text-[11px]">{label}</span>
      <select
        aria-label={label}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        className={`${FIELD} px-2 py-1 text-xs`}
      >
        {placeholder !== undefined && <option value="">{placeholder}</option>}
        {options.map((o) => (
          <option key={o.value} value={o.value}>
            {o.label}
          </option>
        ))}
      </select>
    </label>
  );
}

function CapaEventForm({ flowId, common, pending, onAdd }: FormProps & { flowId: string }) {
  const t = useT();
  const eventLabel = useEventLabel();
  const { data: events } = useFlowTriggerEvents(flowId);
  const capaEvents = useMemo(
    () => (events ?? []).filter((e) => e.source !== CORE_SOURCE && !e.flowOnly),
    [events],
  );
  const [key, setKey] = useState("");
  const event = capaEvents.find((e) => `${e.source}/${e.type}` === key) ?? null;
  const { data: listeners, isLoading } = useFlowTriggerListeners(
    flowId,
    event ? { source: event.source, type: event.type } : null,
  );
  const [agentId, setAgentId] = useState("");
  const listener = listeners?.find((a) => a.id === agentId) ?? listeners?.[0] ?? null;
  const [settings, setSettings] = useState<TriggerSettings>({});
  const shown = event ? { ...initialSettings(event, undefined), ...settings } : {};
  const problems = event ? settingProblems(event, shown, t) : {};
  return (
    <>
      <Select
        label={t("Event", "Ereignis")}
        value={key}
        onChange={(v) => {
          setKey(v);
          setSettings({});
          setAgentId("");
        }}
        placeholder={t("Select…", "Auswählen…")}
        options={capaEvents.map((e) => ({ value: `${e.source}/${e.type}`, label: eventLabel(e) }))}
      />
      {capaEvents.length === 0 && events && (
        <p className={HINT}>
          {t("No capa offers an event yet.", "Noch keine Capa bietet ein Ereignis an.")}
        </p>
      )}
      {event && !isLoading && listeners && listeners.length === 0 && (
        <p role="note" className="text-[11px] text-[color:var(--status-warning)]">
          {t(
            "None of this flow's agents has a login for this capa. Give one of them a login for its tools first.",
            "Keiner der Agenten dieses Flows hat eine Anmeldung für diese Capa. Gib zuerst einem von ihnen eine Anmeldung für ihre Werkzeuge.",
          )}
        </p>
      )}
      {event && listeners && listeners.length > 0 && listener && (
        <>
          <Select
            label={t("Listening agent", "Zuhörender Agent")}
            value={listener.id}
            onChange={setAgentId}
            options={listeners.map((a) => ({ value: a.id, label: a.name }))}
          />
          <span className={HINT}>
            {t(
              "The event is read through this agent's login for the capa.",
              "Das Ereignis wird über die Anmeldung dieses Agenten für die Capa gelesen.",
            )}
          </span>
          <TriggerSettingsForm
            agentId={listener.id}
            flowId={flowId}
            event={event}
            settings={shown}
            onChange={setSettings}
            problems={problems}
          />
          {common}
          <AddButton
            disabled={pending || Object.keys(problems).length > 0}
            onClick={() =>
              onAdd({
                kind: "event",
                eventSource: event.source,
                eventType: event.type,
                agentId: listener.id,
                eventConfig: event.config.length > 0 ? shown : undefined,
              })
            }
          />
        </>
      )}
    </>
  );
}

function AgentRunForm({ common, pending, onAdd }: FormProps) {
  const t = useT();
  const { data: agents } = useFlowTriggerSourceAgents(true);
  const [agentId, setAgentId] = useState("");
  const [outcome, setOutcome] = useState("any");
  return (
    <>
      <Select
        label={t("Agent", "Agent")}
        value={agentId}
        onChange={setAgentId}
        placeholder={t("Select…", "Auswählen…")}
        options={(agents ?? []).map((a) => ({ value: a.id, label: a.name }))}
      />
      <Select
        label={t("Outcome", "Ergebnis")}
        value={outcome}
        onChange={setOutcome}
        options={OUTCOMES(t)}
      />
      <span className={HINT}>
        {t(
          "The finished run's result arrives as {{event.…}}.",
          "Das Ergebnis des beendeten Runs kommt als {{event.…}} an.",
        )}
      </span>
      {common}
      <AddButton
        disabled={pending || !agentId}
        onClick={() =>
          onAdd({
            kind: "event",
            eventSource: CORE_SOURCE,
            eventType: AGENT_RUN_FINISHED,
            eventConfig: { source_agent_id: agentId, outcome },
          })
        }
      />
    </>
  );
}

function FlowRunForm({ flowId, common, pending, onAdd }: FormProps & { flowId: string }) {
  const t = useT();
  const { data: flows } = useFlows();
  const [sourceId, setSourceId] = useState("");
  const [status, setStatus] = useState("any");
  const [condition, setCondition] = useState("");
  return (
    <>
      <Select
        label={t("Flow", "Flow")}
        value={sourceId}
        onChange={setSourceId}
        placeholder={t("Select…", "Auswählen…")}
        options={(flows ?? [])
          .filter((f) => f.id !== flowId)
          .map((f) => ({ value: f.id, label: f.name }))}
      />
      <Select
        label={t("Status", "Status")}
        value={status}
        onChange={setStatus}
        options={STATUSES(t)}
      />
      <ConditionInput value={condition} onChange={setCondition} />
      {common}
      <AddButton
        disabled={pending || !sourceId}
        onClick={() =>
          onAdd({
            kind: "event",
            eventSource: CORE_SOURCE,
            eventType: FLOW_RUN_FINISHED,
            eventConfig: {
              source_flow_id: sourceId,
              status,
              ...(condition.trim() ? { condition: condition.trim() } : {}),
            },
          })
        }
      />
    </>
  );
}
