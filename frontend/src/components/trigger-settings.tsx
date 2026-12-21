// The settings of a trigger a capa brings, rendered from the capa's own
// declaration (`TriggerConfigField`, GET /trigger-events): a switch for a
// boolean, a dropdown for a select, chips for a list, an input for text, each
// with its help text. Choices that come from the connection (`optionsFrom`)
// are read through the agent's login; when they cannot be read the field
// takes a typed value, which the server checks like any other. Used by the
// agent's trigger settings and by the hire wizard, which has no agent yet and
// so always types.
import { useState } from "react";
import { X } from "lucide-react";

import {
  type TriggerEventConfigField,
  type TriggerEventDTO,
  type TriggerSettingValue,
  type TriggerSettingsLogin,
  useTriggerSettingOptions,
} from "@/lib/hooks";
import { type Lang, resolveTranslation, useLang, useT } from "@/lib/i18n";
import { cn } from "@/lib/utils";

export type TriggerSettings = Record<string, TriggerSettingValue>;

type Translate = (en: string, de?: string) => string;

const INPUT =
  "mt-1 w-full rounded-md border border-border bg-background/40 px-3 py-2 text-sm outline-none focus:border-primary/50";
const LIST_ITEM_MAX = 100;

function splitList(value: string): string[] {
  return [
    ...new Set(
      value
        .split(/[,;\n]+/)
        .map((part) => part.trim())
        .filter(Boolean),
    ),
  ];
}

/** A setting's default as the value its kind stores. */
export function defaultSetting(field: TriggerEventConfigField): TriggerSettingValue {
  if (field.kind === "boolean") return field.default === "true";
  if (field.kind === "list") return splitList(field.default);
  return field.default;
}

/** A stored or default value as the kind's own type: a trigger saved before
 *  its capa declared kinds holds strings throughout. */
function asKind(field: TriggerEventConfigField, value: TriggerSettingValue | undefined) {
  if (value === undefined || value === null) return defaultSetting(field);
  if (field.kind === "boolean") return typeof value === "boolean" ? value : value === "true";
  if (field.kind === "list")
    return Array.isArray(value) ? value : typeof value === "string" ? splitList(value) : [];
  return typeof value === "string" ? value : defaultSetting(field);
}

/** The settings a form starts with: the trigger's own, else each default. */
export function initialSettings(
  event: TriggerEventDTO,
  stored: TriggerSettings | undefined,
): TriggerSettings {
  return Object.fromEntries(
    event.config.map((field) => [field.key, asKind(field, stored?.[field.key])]),
  );
}

/** Why the settings cannot be saved yet, by setting key. The server checks
 *  again; this only spares a round trip for what is plain to see. */
export function settingProblems(
  event: TriggerEventDTO,
  settings: TriggerSettings,
  t: Translate,
): Record<string, string> {
  const out: Record<string, string> = {};
  for (const field of event.config) {
    const value = settings[field.key];
    const empty =
      field.kind === "list"
        ? !Array.isArray(value) || value.length === 0
        : field.kind !== "boolean" && !(typeof value === "string" && value.trim());
    // A text setting filled from the connection's setup may stay empty.
    if (field.required && empty && !field.default && !field.defaultFrom)
      out[field.key] = t("This is required.", "Das ist erforderlich.");
    if (field.kind === "list" && Array.isArray(value)) {
      const max = field.maxItems || 20;
      if (value.length > max)
        out[field.key] = t("At most {n} entries.", "Höchstens {n} Einträge.").replace(
          "{n}",
          String(max),
        );
    }
  }
  return out;
}

function optionLabel(
  option: { value: string; label: string; labelTranslations?: Record<string, string> },
  lang: Lang,
): string {
  return resolveTranslation(option.label || option.value, option.labelTranslations, lang);
}

/** One setting in a few words ("Label: value"), or "" when it says nothing.
 *  `choices` names values the connection listed (a channel by its name). */
function settingPart(
  field: TriggerEventConfigField,
  stored: TriggerSettingValue | undefined,
  lang: Lang,
  choices: { value: string; label: string }[] = [],
): string {
  const value = asKind(field, stored);
  const label = resolveTranslation(field.label, field.labelTranslations, lang);
  const named = (raw: string) => {
    const option = field.options?.find((o) => o.value === raw);
    if (option) return optionLabel(option, lang);
    return choices.find((c) => c.value === raw)?.label || raw;
  };
  if (field.kind === "boolean") return value === true ? label : "";
  if (Array.isArray(value)) {
    if (value.length === 0) return "";
    const more = value.length > 3 ? ` +${value.length - 3}` : "";
    return `${label}: ${value.slice(0, 3).map(named).join(", ")}${more}`;
  }
  return typeof value === "string" && value ? `${label}: ${named(value)}` : "";
}

/** A trigger's settings in a few words, for a list of triggers: each setting
 *  that says something, as "Label: value". */
export function settingsSummary(
  event: TriggerEventDTO,
  stored: TriggerSettings | undefined,
  _t: Translate,
  lang: Lang,
): string[] {
  return event.config.map((field) => settingPart(field, stored?.[field.key], lang)).filter(Boolean);
}

function SummaryPart({
  agentId,
  event,
  field,
  stored,
}: {
  agentId?: string;
  event: TriggerEventDTO;
  field: TriggerEventConfigField;
  stored: TriggerSettingValue | undefined;
}) {
  const { lang } = useLang();
  const { data } = useTriggerSettingOptions(agentId, event, field.key, !!field.optionsFrom);
  const text = settingPart(field, stored, lang, data?.options);
  return text ? (
    <span className="after:mx-1 after:content-['·'] last:after:content-none">{text}</span>
  ) : null;
}

/** The same at a glance in a list of triggers, with what the connection
 *  lists (a channel, a folder) shown by its name. */
export function TriggerSettingsSummary({
  agentId,
  event,
  stored,
}: {
  agentId?: string;
  event: TriggerEventDTO;
  stored: TriggerSettings | undefined;
}) {
  return (
    <p className="mt-1 truncate text-[11px] text-muted-foreground empty:hidden">
      {event.config.map((field) => (
        <SummaryPart
          key={field.key}
          agentId={agentId}
          event={event}
          field={field}
          stored={stored?.[field.key]}
        />
      ))}
    </p>
  );
}

function Switch({
  checked,
  onChange,
  label,
  disabled,
}: {
  checked: boolean;
  onChange: (next: boolean) => void;
  label: string;
  disabled?: boolean;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={label}
      disabled={disabled}
      onClick={() => onChange(!checked)}
      className={cn(
        "relative h-5 w-9 shrink-0 rounded-full border transition disabled:opacity-50",
        checked ? "border-primary bg-primary/40" : "border-border bg-background/40",
      )}
    >
      <span
        className={cn(
          "absolute top-0.5 h-3.5 w-3.5 rounded-full transition-all",
          checked ? "left-4 bg-primary" : "left-0.5 bg-muted-foreground",
        )}
      />
    </button>
  );
}

function ListInput({
  field,
  label,
  value,
  onChange,
  choices,
  freeText,
}: {
  field: TriggerEventConfigField;
  label: string;
  value: string[];
  onChange: (next: string[]) => void;
  choices: { value: string; label: string }[];
  freeText: boolean;
}) {
  const t = useT();
  const [draft, setDraft] = useState("");
  const [tooLong, setTooLong] = useState(false);
  const max = field.maxItems || 20;
  const full = value.length >= max;
  const labelOf = (raw: string) => choices.find((c) => c.value === raw)?.label ?? raw;

  function add(raw: string) {
    const next = [...value];
    const refused: string[] = [];
    for (const part of splitList(raw)) {
      if (next.length >= max) break;
      // An entry that is too long is said and kept in the field to be
      // corrected, never dropped without a word.
      if (part.length > LIST_ITEM_MAX) refused.push(part);
      else if (!next.includes(part)) next.push(part);
    }
    onChange(next);
    setTooLong(refused.length > 0);
    setDraft(refused.join(", "));
  }

  const open = choices.filter((c) => !value.includes(c.value));
  return (
    <div className="mt-1 space-y-1.5">
      {value.length > 0 && (
        <ul className="flex flex-wrap gap-1.5" aria-label={label}>
          {value.map((item) => (
            <li
              key={item}
              className="inline-flex items-center gap-1 rounded-full border border-border bg-background/40 px-2 py-0.5 text-xs"
            >
              {labelOf(item)}
              <button
                type="button"
                aria-label={t("Remove {name}", "{name} entfernen").replace("{name}", labelOf(item))}
                onClick={() => onChange(value.filter((v) => v !== item))}
                className="text-muted-foreground transition hover:text-foreground"
              >
                <X className="h-3 w-3" />
              </button>
            </li>
          ))}
        </ul>
      )}
      {open.length > 0 && (
        <select
          aria-label={t("Add to {name}", "Zu {name} hinzufügen").replace("{name}", label)}
          value=""
          disabled={full}
          onChange={(e) => e.target.value && add(e.target.value)}
          className={cn(INPUT, "mt-0")}
        >
          <option value="">{t("Choose…", "Auswählen…")}</option>
          {open.map((choice) => (
            <option key={choice.value} value={choice.value}>
              {choice.label}
            </option>
          ))}
        </select>
      )}
      {freeText && (
        <input
          aria-label={label}
          value={draft}
          disabled={full}
          maxLength={LIST_ITEM_MAX * 4}
          onChange={(e) => {
            setDraft(e.target.value);
            setTooLong(false);
          }}
          onKeyDown={(e) => {
            if ((e.key === "Enter" || e.key === ",") && draft.trim()) {
              e.preventDefault();
              add(draft);
            }
          }}
          onBlur={() => draft.trim() && add(draft)}
          placeholder={
            full
              ? t("At most {n} entries.", "Höchstens {n} Einträge.").replace("{n}", String(max))
              : t("Type and press Enter", "Eingeben und Enter drücken")
          }
          className={cn(INPUT, "mt-0")}
        />
      )}
      {tooLong && (
        <span role="alert" className="block text-[11px] text-destructive">
          {t(
            "An entry is at most {n} characters; that one was not added.",
            "Ein Eintrag hat höchstens {n} Zeichen; dieser wurde nicht hinzugefügt.",
          ).replace("{n}", String(LIST_ITEM_MAX))}
        </span>
      )}
    </div>
  );
}

function SettingField({
  agentId,
  login,
  flowId,
  event,
  field,
  value,
  onChange,
  problem,
}: {
  agentId?: string;
  login?: TriggerSettingsLogin;
  flowId?: string;
  event: TriggerEventDTO;
  field: TriggerEventConfigField;
  value: TriggerSettingValue;
  onChange: (next: TriggerSettingValue) => void;
  problem?: string;
}) {
  const t = useT();
  const { lang } = useLang();
  const label = resolveTranslation(field.label, field.labelTranslations, lang);
  const help = field.help ? resolveTranslation(field.help, field.helpTranslations, lang) : "";
  const fromConnection = !!field.optionsFrom;
  const { data: fetched, isLoading } = useTriggerSettingOptions(
    agentId,
    event,
    field.key,
    fromConnection,
    login,
    flowId,
  );
  const choices = fromConnection
    ? (fetched?.options ?? [])
    : (field.options ?? []).map((o) => ({ value: o.value, label: optionLabel(o, lang) }));
  // The connection could not be asked (or there is neither an agent nor a
  // login yet): type it.
  const typed = fromConnection && !isLoading && ((!agentId && !login) || !fetched?.available);
  const listId = `trigger-setting-${event.source}-${field.key}`;

  const note = (
    <>
      {help && <span className="mt-1 block text-[11px] text-muted-foreground">{help}</span>}
      {fromConnection && typed && (agentId || login) && (
        <span className="mt-1 block text-[11px] text-muted-foreground">
          {t(
            "The choices could not be read from the connection. Type the value.",
            "Die Auswahl konnte nicht aus der Verbindung gelesen werden. Gib den Wert ein.",
          )}
        </span>
      )}
      {fetched?.truncated && (
        <span className="mt-1 block text-[11px] text-muted-foreground">
          {t(
            "Only the first choices are listed. Type one that is missing.",
            "Nur die ersten Einträge sind aufgeführt. Gib einen fehlenden ein.",
          )}
        </span>
      )}
      {problem && (
        <span role="alert" className="mt-1 block text-[11px] text-destructive">
          {problem}
        </span>
      )}
    </>
  );
  const caption = (
    <span className="text-[11px] text-muted-foreground">
      {label}
      {field.required && <span aria-hidden> *</span>}
    </span>
  );

  if (field.kind === "boolean") {
    return (
      <div className="text-sm">
        <div className="flex min-h-9 items-center gap-2">
          <Switch checked={value === true} onChange={onChange} label={label} />
          <span>{label}</span>
        </div>
        {note}
      </div>
    );
  }
  if (field.kind === "list") {
    return (
      <div className="text-sm">
        {caption}
        <ListInput
          field={field}
          label={label}
          value={Array.isArray(value) ? value : []}
          onChange={onChange}
          choices={choices}
          freeText={fromConnection || choices.length === 0}
        />
        {note}
      </div>
    );
  }
  if (field.kind === "select" && !fromConnection) {
    return (
      <label className="block text-sm">
        {caption}
        <select
          aria-label={label}
          value={typeof value === "string" ? value : ""}
          onChange={(e) => onChange(e.target.value)}
          className={INPUT}
        >
          {!field.required && <option value="">—</option>}
          {choices.map((choice) => (
            <option key={choice.value} value={choice.value}>
              {choice.label}
            </option>
          ))}
        </select>
        {note}
      </label>
    );
  }
  return (
    <label className="block text-sm">
      {caption}
      <input
        aria-label={label}
        value={typeof value === "string" ? value : ""}
        onChange={(e) => onChange(e.target.value)}
        maxLength={200}
        list={fromConnection && choices.length > 0 ? listId : undefined}
        placeholder={
          field.defaultFrom
            ? t("From the connection's setup", "Aus der Einrichtung der Verbindung")
            : field.default
        }
        className={INPUT}
      />
      {fromConnection && choices.length > 0 && (
        <datalist id={listId}>
          {choices.map((choice) => (
            <option key={choice.value} value={choice.value}>
              {choice.label}
            </option>
          ))}
        </datalist>
      )}
      {note}
    </label>
  );
}

/** Every setting of the event, in the capa's order. `agentId` lets the
 *  choices come from the agent's connection, `login` from a login chosen
 *  before the agent exists; without either they are typed. */
export function TriggerSettingsForm({
  agentId,
  login,
  flowId,
  event,
  settings,
  onChange,
  problems = {},
}: {
  agentId?: string;
  login?: TriggerSettingsLogin;
  /** A flow's trigger: `agentId` is its listening agent, and the choices
   *  are read through the flow. */
  flowId?: string;
  event: TriggerEventDTO;
  settings: TriggerSettings;
  onChange: (next: TriggerSettings) => void;
  problems?: Record<string, string>;
}) {
  return (
    <>
      {event.config.map((field) => (
        <SettingField
          key={field.key}
          agentId={agentId}
          login={login}
          flowId={flowId}
          event={event}
          field={field}
          value={settings[field.key] ?? defaultSetting(field)}
          onChange={(next) => onChange({ ...settings, [field.key]: next })}
          problem={problems[field.key]}
        />
      ))}
    </>
  );
}

export { Switch as TriggerSwitch };
