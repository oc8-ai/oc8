import { useMemo, useState } from "react";
import { ArrowRight, Check, CircleCheck, Plus, Trash2 } from "lucide-react";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { useLang, useT } from "@/lib/i18n";
import {
  fieldKey,
  offeredOps,
  opLabel,
  scopeFields,
  UI_OPS_BY_TYPE,
  understoodAs,
  type ConnectionActions,
  type FieldOption,
  type GuardrailRule,
  type Op,
  type RuleCondition,
  type RuleStatus,
  type State,
} from "@/lib/guardrail-rules";
import { ScopeSelect, StateWord } from "@/components/guardrails/state-meta";
import { scopeChoices, STATES, stateLabel } from "@/components/guardrails/state-words";

/** One condition row while it is edited: the value as typed. */
interface Draft {
  key: string;
  field: string;
  op: Op;
  /** One value, or the two bounds of `between`. */
  value: string;
  value2: string;
  then: State;
  /** A stored comparison the form does not offer (a migrated `lte`): kept
   *  while it and its field stay as they are. */
  legacy?: { op: Op; field: string };
}

let nextKey = 0;
function key(): string {
  nextKey += 1;
  return `c${nextKey}`;
}

function toText(value: unknown): string {
  if (value === null || value === undefined) return "";
  if (Array.isArray(value)) return value.map(String).join(", ");
  return String(value);
}

function draftOf(cond: RuleCondition, ruleState: State | null): Draft {
  const between = cond.op === "between" && Array.isArray(cond.value);
  return {
    key: key(),
    field: fieldKey(cond.field),
    op: cond.op,
    value: between ? toText((cond.value as unknown[])[0]) : toText(cond.value),
    value2: between ? toText((cond.value as unknown[])[1]) : "",
    then: cond.then ?? ruleState ?? "approval",
    legacy: UI_OPS_BY_TYPE[cond.type].includes(cond.op)
      ? undefined
      : { op: cond.op, field: fieldKey(cond.field) },
  };
}

/** Whether row `d` may keep its comparison: one the form offers for its
 *  field, its then and the base state -- or its unchanged legacy one. */
function opAllowed(d: Draft, field: FieldOption, state: State | null): boolean {
  if (d.legacy && d.legacy.op === d.op && d.legacy.field === d.field) return true;
  return offeredOps(field, d.then, state).includes(d.op);
}

const INPUT =
  "h-8 rounded-md border border-input bg-transparent px-2 text-xs shadow-sm outline-none focus:ring-1 focus:ring-ring";

/** A condition's value for the rule, or undefined when it is not valid. */
function conditionValue(d: Draft, field: FieldOption): unknown {
  const num = (s: string) => {
    const n = Number(s.trim().replace(",", "."));
    return s.trim() !== "" && Number.isFinite(n) ? n : undefined;
  };
  if (d.op === "within_days") {
    const n = num(d.value);
    return n !== undefined && Number.isInteger(n) && n >= 0 ? n : undefined;
  }
  if (d.op === "between") {
    const read = field.type === "number" ? num : (s: string) => (s.trim() ? s.trim() : undefined);
    const low = read(d.value);
    const high = read(d.value2);
    return low !== undefined && high !== undefined ? [low, high] : undefined;
  }
  if (field.type === "number") return num(d.value);
  if (field.type === "boolean")
    return d.value === "true" ? true : d.value === "false" ? false : undefined;
  if (d.op === "one_of" || d.op === "not_one_of") {
    const items = d.value
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
    return items.length > 0 ? items : undefined;
  }
  return d.value.trim() ? d.value.trim() : undefined;
}

/** The structured form of one rule, opened in place by "Bearbeiten": its
 *  scope, its base state, conditions `wenn [Feld] [Vergleich] [Wert] dann
 *  [Zustand]`, and how oc8 checks it. Fields are the scope's checkable ones;
 *  comparisons those the form offers for the field's type. */
export function RuleEditForm({
  rule,
  catalog,
  status,
  onDone,
  onCancel,
}: {
  rule: GuardrailRule;
  catalog: readonly ConnectionActions[];
  status?: RuleStatus;
  onDone: (next: GuardrailRule) => void;
  onCancel: () => void;
}) {
  const t = useT();
  const { lang } = useLang();
  const [scope, setScope] = useState(rule.scope);
  const [state, setState] = useState<State | null>(rule.state);
  const [rows, setRows] = useState<Draft[]>(() =>
    rule.conditions.map((c) => draftOf(c, rule.state)),
  );
  const fields = useMemo(() => scopeFields(scope, catalog), [scope, catalog]);
  const byKey = useMemo(() => new Map(fields.map((f) => [fieldKey(f.ref), f])), [fields]);
  const choices = scopeChoices(rule.scope, catalog, t);

  const update = (k: string, patch: Partial<Draft>) =>
    setRows((prev) => prev.map((r) => (r.key === k ? { ...r, ...patch } : r)));

  const built = rows.map((d) => {
    const field = byKey.get(d.field);
    if (!field) return null;
    if (!opAllowed(d, field, state)) return null;
    const value = conditionValue(d, field);
    if (value === undefined) return null;
    const cond: RuleCondition = {
      field: field.ref,
      type: field.type,
      op: d.op,
      value,
      then: d.then,
    };
    return cond;
  });
  const valid =
    built.every((c) => c !== null) && (state !== null || rows.length > 0 || rule.limit != null);

  const done = () => {
    if (!valid) return;
    const next: GuardrailRule = {
      ...rule,
      scope,
      state,
      conditions: built as RuleCondition[],
      accepted: true,
      // The person's edit: theirs from now on.
      origin: "user",
    };
    next.understoodAs = understoodAs(next, catalog)[0];
    onDone(next);
  };

  const addRow = () => {
    const field = fields[0];
    if (!field) return;
    const op = offeredOps(field, "auto", state)[0];
    setRows((prev) => [
      ...prev,
      { key: key(), field: fieldKey(field.ref), op, value: "", value2: "", then: "auto" },
    ]);
  };

  const how =
    status?.check === "checkable"
      ? String(
          (lang === "de" ? status.detail.how : status.detail.how_en) ?? status.detail.how ?? "",
        )
      : "";
  const test = typeof status?.detail.test === "string" ? status.detail.test : "";

  return (
    <div className="space-y-2.5">
      <div className="space-y-2.5 rounded-md border border-border/70 bg-panel p-3 text-xs">
        <div className="flex flex-wrap items-center gap-2">
          <Label wide>{t("Applies to", "Gilt für")}</Label>
          <ScopeSelect value={scope} choices={choices} onChange={setScope} />
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Label wide>{t("Basically", "Grundsätzlich")}</Label>
          <ToggleGroup
            type="single"
            variant="outline"
            size="sm"
            aria-label={t("Basically", "Grundsätzlich")}
            value={state ?? ""}
            onValueChange={(v) => {
              if (v) setState(v as State);
              else if (rows.length > 0 || rule.limit != null) setState(null);
            }}
          >
            {STATES.map((s) => (
              <ToggleGroupItem key={s} value={s} className="h-7 gap-1 px-2 text-xs">
                <StateWord state={s} />
              </ToggleGroupItem>
            ))}
          </ToggleGroup>
        </div>
        {rows.map((d, index) => {
          const field = byKey.get(d.field);
          const ops = field ? offeredOps(field, d.then, state) : [];
          return (
            <div
              key={d.key}
              data-testid="condition-row"
              className="flex flex-wrap items-center gap-1.5"
            >
              <Label wide>{index === 0 ? t("Exception", "Ausnahme") : ""}</Label>
              <Label>{t("if", "wenn")}</Label>
              <Select
                value={field ? d.field : ""}
                onValueChange={(v) => {
                  const f = byKey.get(v);
                  if (!f) return;
                  const allowed = offeredOps(f, d.then, state);
                  update(d.key, {
                    field: v,
                    op: allowed.includes(d.op) ? d.op : allowed[0],
                    value: "",
                    value2: "",
                  });
                }}
              >
                <SelectTrigger
                  aria-label={t("Field", "Feld")}
                  className="h-8 w-auto gap-1.5 px-2 text-xs"
                >
                  <SelectValue placeholder={t("Field", "Feld")}>
                    {field?.label ?? t("Field", "Feld")}
                  </SelectValue>
                </SelectTrigger>
                <SelectContent>
                  {fields.map((f) => (
                    <SelectItem key={fieldKey(f.ref)} value={fieldKey(f.ref)} className="text-xs">
                      {f.label}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              <Select value={d.op} onValueChange={(v) => update(d.key, { op: v as Op })}>
                <SelectTrigger
                  aria-label={t("Comparison", "Vergleich")}
                  className="h-8 w-auto gap-1.5 px-2 text-xs"
                >
                  <SelectValue>{opLabel(d.op, t)}</SelectValue>
                </SelectTrigger>
                <SelectContent>
                  {ops.map((op) => (
                    <SelectItem key={op} value={op} className="text-xs">
                      {opLabel(op, t)}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              {field && <ValueInput draft={d} field={field} onChange={(p) => update(d.key, p)} />}
              <Label>{t("then", "dann")}</Label>
              <Select
                value={d.then}
                onValueChange={(v) => {
                  const then = v as State;
                  const allowed = field ? offeredOps(field, then, state) : [];
                  update(d.key, { then, op: allowed.includes(d.op) ? d.op : (allowed[0] ?? d.op) });
                }}
              >
                <SelectTrigger
                  aria-label={t("State", "Zustand")}
                  className="h-8 w-auto gap-1.5 px-2 text-xs"
                >
                  <SelectValue>{stateLabel(d.then, t)}</SelectValue>
                </SelectTrigger>
                <SelectContent>
                  {STATES.map((s) => (
                    <SelectItem key={s} value={s} className="text-xs">
                      <StateWord state={s} />
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              <button
                type="button"
                aria-label={t("Remove condition", "Bedingung entfernen")}
                onClick={() => setRows((prev) => prev.filter((r) => r.key !== d.key))}
                className="rounded-md p-1 text-muted-foreground hover:bg-accent hover:text-foreground"
              >
                <Trash2 className="h-3.5 w-3.5" aria-hidden />
              </button>
              {field && !opAllowed(d, field, state) && (
                <span
                  className="basis-full text-[11px] sm:pl-[7.5rem]"
                  style={{ color: "var(--status-warning)" }}
                >
                  {t(
                    "This comparison is not allowed here: on an address it would let too much through.",
                    "Dieser Vergleich ist hier nicht erlaubt: bei einer Adresse ließe er zu viel durch.",
                  )}
                </span>
              )}
            </div>
          );
        })}
        {rule.limit != null && (
          <div className="flex flex-wrap items-center gap-2">
            <Label wide>{t("Limit", "Obergrenze")}</Label>
            <span>
              {rule.limit.per === "day"
                ? t("at most {n} per day", "höchstens {n} pro Tag").replace(
                    "{n}",
                    String(rule.limit.max),
                  )
                : t("at most {n} per hour", "höchstens {n} pro Stunde").replace(
                    "{n}",
                    String(rule.limit.max),
                  )}
            </span>
          </div>
        )}
        <div className="sm:pl-[7.5rem]">
          {fields.length > 0 ? (
            <button
              type="button"
              onClick={addRow}
              className="inline-flex items-center gap-1 rounded-md text-xs text-primary hover:underline"
            >
              <Plus className="h-3.5 w-3.5" aria-hidden />
              {t("another condition", "weitere Bedingung")}
            </button>
          ) : (
            <span className="text-muted-foreground">
              {t(
                "Nothing here can be checked as a condition.",
                "Hier lässt sich nichts als Bedingung prüfen.",
              )}
            </span>
          )}
        </div>
      </div>
      {how && (
        <div className="flex flex-wrap items-center gap-1.5 rounded-md border border-dashed border-border bg-background/40 px-3 py-2 text-xs">
          <span className="mr-1 text-[10px] uppercase tracking-widest text-muted-foreground">
            {t("How oc8 checks this", "So prüft oc8 das")}
          </span>
          <ArrowRight className="h-3 w-3 text-muted-foreground" aria-hidden />
          <span>{how}</span>
          {test && <span className="text-muted-foreground">· {test}</span>}
          <CircleCheck
            className="h-3.5 w-3.5"
            style={{ color: "var(--status-running)" }}
            aria-hidden
          />
        </div>
      )}
      <div className="flex gap-2">
        <button
          type="button"
          onClick={done}
          disabled={!valid}
          className="inline-flex items-center gap-1 rounded-md bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground transition hover:brightness-110 disabled:cursor-not-allowed disabled:opacity-50"
        >
          <Check className="h-3.5 w-3.5" aria-hidden />
          {t("Done", "Fertig")}
        </button>
        <button
          type="button"
          onClick={onCancel}
          className="rounded-md border border-border px-3 py-1.5 text-xs text-muted-foreground transition hover:bg-accent hover:text-foreground"
        >
          {t("Cancel", "Abbrechen")}
        </button>
      </div>
    </div>
  );
}

function Label({ children, wide = false }: { children: React.ReactNode; wide?: boolean }) {
  return (
    <span
      className={`${wide ? "w-28 " : ""}shrink-0 text-[11px] uppercase tracking-wider text-muted-foreground`}
    >
      {children}
    </span>
  );
}

function ValueInput({
  draft,
  field,
  onChange,
}: {
  draft: Draft;
  field: FieldOption;
  onChange: (patch: Partial<Draft>) => void;
}) {
  const t = useT();
  const label = t("Value", "Wert");
  if (field.type === "boolean") {
    return (
      <select
        aria-label={label}
        value={draft.value}
        onChange={(e) => onChange({ value: e.target.value })}
        className={INPUT}
      >
        <option value="" />
        <option value="true">{t("yes", "ja")}</option>
        <option value="false">{t("no", "nein")}</option>
      </select>
    );
  }
  if (draft.op === "within_days") {
    return (
      <input
        type="number"
        min={0}
        aria-label={label}
        value={draft.value}
        onChange={(e) => onChange({ value: e.target.value })}
        className={`${INPUT} w-20`}
      />
    );
  }
  const type = field.type === "number" ? "number" : field.type === "date" ? "date" : "text";
  const placeholder =
    draft.op === "one_of" && field.enumValues?.length ? field.enumValues.join(", ") : undefined;
  if (draft.op === "between") {
    return (
      <span className="inline-flex items-center gap-1">
        <input
          type={type}
          aria-label={t("From", "Von")}
          value={draft.value}
          onChange={(e) => onChange({ value: e.target.value })}
          className={`${INPUT} w-24`}
        />
        <span className="text-muted-foreground">{t("and", "und")}</span>
        <input
          type={type}
          aria-label={t("To", "Bis")}
          value={draft.value2}
          onChange={(e) => onChange({ value2: e.target.value })}
          className={`${INPUT} w-24`}
        />
      </span>
    );
  }
  return (
    <input
      type={type}
      aria-label={label}
      placeholder={placeholder}
      value={draft.value}
      onChange={(e) => onChange({ value: e.target.value })}
      className={`${INPUT} ${type === "text" ? "w-40" : "w-28"}`}
    />
  );
}
