import { useEffect, useMemo, useRef, useState } from "react";
import { ArrowRight, Check, CircleCheck, Database, Plus, RotateCw, Trash2 } from "lucide-react";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { useLang, useT } from "@/lib/i18n";
import { reasonWords, refusalWords } from "@/lib/guardrail-words";
import { setupError, useRetestRule } from "@/lib/guardrails-api";
import {
  canonicalDomain,
  fieldKey,
  formatTestEvidence,
  isMoneyField,
  isOneTool,
  loosens,
  MAX_DOMAINS,
  offeredOps,
  opLabel,
  scopeFields,
  UI_OPS_BY_TYPE,
  understoodAs,
  type ConnectionActions,
  type FieldOption,
  type FieldRef,
  type FieldType,
  type GuardrailRule,
  type Op,
  type RuleCondition,
  type RuleStatus,
  type State,
} from "@/lib/guardrail-rules";
import { ScopeSelect, StateWord } from "@/components/guardrails/state-meta";
import { scopeChoices, STATES, stateLabel } from "@/components/guardrails/state-words";
import { RecordFieldPicker } from "@/components/guardrails/record-field-picker";

/** The field select's entry that opens the record field picker. */
const RECORD_PICK = "\u0000record-pick";

/** A record field as the form offers it: its full dotted path as its label
 *  (F12), the comparisons of its type. */
function recordOption(ref: FieldRef, label: string, type: FieldType, money = false): FieldOption {
  return { ref, label, type, ops: [...UI_OPS_BY_TYPE[type]], money };
}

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
  const domains = cond.op === "all_in_domains";
  return {
    key: key(),
    field: fieldKey(cond.field),
    op: cond.op,
    value: between
      ? toText((cond.value as unknown[])[0])
      : domains && Array.isArray(cond.value)
        ? cond.value.map((d) => String(d).replace(/^@/, "")).join(", ")
        : toText(cond.value),
    value2: between ? toText((cond.value as unknown[])[1]) : "",
    then: cond.then ?? ruleState ?? "approval",
    // Every recipient's one comparison is offered (`offeredOps`), not legacy.
    legacy:
      domains || UI_OPS_BY_TYPE[cond.type].includes(cond.op)
        ? undefined
        : { op: cond.op, field: fieldKey(cond.field) },
  };
}

/** The typed domains, split on commas, semicolons or whitespace, each canonical
 *  (`canonicalDomain`) and once; undefined when one is not a domain, none
 *  is left, or there are more than `MAX_DOMAINS`. */
function domainsValue(text: string): string[] | undefined {
  const out: string[] = [];
  for (const raw of text.split(/[\s,;]+/).filter(Boolean)) {
    const domain = canonicalDomain(raw);
    if (domain === null) return undefined;
    if (!out.includes(domain)) out.push(domain);
  }
  return out.length > 0 && out.length <= MAX_DOMAINS ? out : undefined;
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
  if (d.op === "all_in_domains") return domainsValue(d.value);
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
 *  comparisons those the form offers for the field's type. On a scope of
 *  exactly one action the field select also offers "Feld aus dem Datensatz
 *  …" (the record field picker) -- only with an agent (`agentId`): before
 *  hire there is none to read with. "So prüft oc8 das" shows how oc8 checks
 *  the rule and, for a record condition, the real-example test; a failed
 *  test offers "Erneut testen". */
export function RuleEditForm({
  rule,
  catalog,
  status,
  agentId,
  onDone,
  onCancel,
}: {
  rule: GuardrailRule;
  catalog: readonly ConnectionActions[];
  status?: RuleStatus;
  /** The agent being edited; none in the hire wizard. */
  agentId?: string;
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
  // Record fields: the rule's own, and those picked since.
  const [records, setRecords] = useState<FieldOption[]>(() =>
    rule.conditions
      .filter((c) => c.field.source === "record" && c.field.checkPath)
      .map((c) => recordOption(c.field, c.field.checkPath?.field ?? "", c.type)),
  );
  // The row the picker fills ("new" for a new row), or null while closed.
  const [picking, setPicking] = useState<string | null>(null);
  const pickerOpen = picking !== null;
  const pickerRef = useRef<HTMLElement>(null);
  useEffect(() => {
    // Focus moves into the picker as it opens.
    if (pickerOpen) pickerRef.current?.focus();
  }, [pickerOpen]);
  const oneTool = isOneTool(scope);
  const fields = useMemo(
    () => [...scopeFields(scope, catalog), ...(isOneTool(scope) ? records : [])],
    [scope, catalog, records],
  );
  const conn = catalog.find((c) => c.connection === scope.connection);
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
  const evidence = (status?.checkPath ?? []).map((e) => {
    const cond = rule.conditions[e.index];
    return {
      index: e.index,
      text: formatTestEvidence(
        e,
        lang === "de" ? "de" : "en",
        cond?.type ?? "text",
        cond ? isMoneyField(cond.field, fields) : false,
      ),
    };
  });
  const notYet = status && status.check !== "checkable" ? reasonWords(status.detail, t) : null;
  const failed = status?.check === "uncheckable" && status.detail.reason === "test_failed";

  const picked = (ref: FieldRef, label: string, type: FieldType, money = false) => {
    const option = recordOption(ref, label, type, money);
    const k = fieldKey(ref);
    setRecords((prev) => [...prev.filter((f) => fieldKey(f.ref) !== k), option]);
    const op = offeredOps(option, "auto", state)[0];
    if (picking === "new") {
      // The new row is the one a further pick in the same picker replaces.
      const rowKey = key();
      setRows((prev) => [
        ...prev,
        { key: rowKey, field: k, op, value: "", value2: "", then: "auto" },
      ]);
      setPicking(rowKey);
    } else if (picking) {
      update(picking, { field: k, op, value: "", value2: "" });
    }
    // The picker stays open: it shows the chosen field's value until "Feld übernehmen".
  };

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
                  if (v === RECORD_PICK) {
                    setPicking(d.key);
                    return;
                  }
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
                  {oneTool && (
                    <SelectItem value={RECORD_PICK} disabled={!agentId} className="text-xs">
                      {agentId
                        ? t("Field of the record …", "Feld aus dem Datensatz …")
                        : t(
                            "Set up on the agent's page after hiring",
                            "Nach dem Einstellen auf der Agent-Seite einrichten",
                          )}
                    </SelectItem>
                  )}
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
              {field && d.op === "all_in_domains" && (
                <span className="basis-full text-[11px] text-muted-foreground sm:pl-[7.5rem]">
                  {/* A loosening match needs each domain exactly; a holding
                      one also catches subdomains (`compare`). */}
                  {loosens(d.then, state)
                    ? t(
                        "Only exactly these domains, no subdomains",
                        "Nur genau diese Domains, keine Subdomains",
                      )
                    : t("Also their subdomains", "Auch ihre Subdomains")}
                </span>
              )}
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
        {picking && agentId && scope.connection && scope.tool && (
          <section
            ref={pickerRef}
            tabIndex={-1}
            aria-label={t("Field of the record", "Feld aus dem Datensatz")}
            className="rounded-md border border-border/70 bg-background/40 p-2.5 outline-none sm:ml-[7.5rem]"
          >
            <div className="mb-1.5 flex items-center justify-between gap-2">
              <span className="text-[11px] uppercase tracking-wider text-muted-foreground">
                {t("Field of the record", "Feld aus dem Datensatz")}
              </span>
              <button
                type="button"
                onClick={() => setPicking(null)}
                className="rounded-md border border-border px-2 py-0.5 text-[11px] hover:bg-accent"
              >
                {t("Use field", "Feld übernehmen")}
              </button>
            </div>
            <RecordFieldPicker
              agentId={agentId}
              connection={scope.connection}
              tool={scope.tool}
              capa={conn?.capa === true}
              readToolLabel={(tool) =>
                conn?.actions.find((a) => a.tool === tool && !a.ownActionId)?.label
              }
              onPick={picked}
            />
          </section>
        )}
        <div className="flex flex-wrap gap-3 sm:pl-[7.5rem]">
          {oneTool && agentId && (
            <button
              type="button"
              onClick={() => setPicking("new")}
              className="inline-flex items-center gap-1 rounded-md text-xs text-primary hover:underline"
            >
              <Database className="h-3.5 w-3.5" aria-hidden />
              {t("Field of the record …", "Feld aus dem Datensatz …")}
            </button>
          )}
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
      {(how || evidence.length > 0 || notYet) && (
        <div className="flex flex-wrap items-center gap-1.5 rounded-md border border-dashed border-border bg-background/40 px-3 py-2 text-xs">
          <span className="mr-1 text-[10px] uppercase tracking-widest text-muted-foreground">
            {t("How oc8 checks this", "So prüft oc8 das")}
          </span>
          <ArrowRight className="h-3 w-3 text-muted-foreground" aria-hidden />
          {how && <span>{how}</span>}
          {test && <span className="text-muted-foreground">· {test}</span>}
          {evidence.map((line) => (
            <span key={line.index} className="text-muted-foreground">
              · {line.text}
            </span>
          ))}
          {how && (
            <CircleCheck
              className="h-3.5 w-3.5"
              style={{ color: "var(--status-running)" }}
              aria-hidden
            />
          )}
          {notYet && (
            <span
              role="status"
              aria-live="polite"
              className="basis-full"
              style={{ color: failed ? "var(--status-warning)" : undefined }}
            >
              {notYet}
            </span>
          )}
          {failed && agentId && (
            <Retest
              agentId={agentId}
              ruleId={rule.id}
              entityFromCall={status?.entityFromCall === true}
            />
          )}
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
    draft.op === "all_in_domains"
      ? t("partner.de, kunde.de", "partner.de, kunde.de")
      : draft.op === "one_of" && field.enumValues?.length
        ? field.enumValues.join(", ")
        : undefined;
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

/** "Erneut testen": test the saved rule again, on an example the person
 *  names ("Beispiel-Nummer") or the system's own. When the check path takes
 *  its entity from each call (`entityFromCall`), the person also names the
 *  kind of record ("Datensatz-Art") the test reads; it only picks the
 *  example, a run reads each call's own. */
function Retest({
  agentId,
  ruleId,
  entityFromCall,
}: {
  agentId: string;
  ruleId: string;
  entityFromCall: boolean;
}) {
  const t = useT();
  const retest = useRetestRule(agentId);
  const [example, setExample] = useState("");
  const [entity, setEntity] = useState("");
  const refusal = retest.isError ? setupError(retest.error) : null;
  const run = () => {
    const text = example.trim();
    const exampleId = /^-?\d{1,15}$/.test(text) ? Number(text) : text || undefined;
    const kind = entityFromCall ? entity.trim() || undefined : undefined;
    retest.mutate({ ruleId, exampleId, entity: kind });
  };
  return (
    <span className="flex basis-full flex-wrap items-center gap-2">
      {entityFromCall && (
        <input
          aria-label={t("Kind of record", "Datensatz-Art")}
          placeholder={t("Kind of record, e.g. account.move", "Datensatz-Art, z. B. account.move")}
          value={entity}
          onChange={(e) => setEntity(e.target.value)}
          className={`${INPUT} w-48`}
        />
      )}
      <input
        aria-label={t("Example number", "Beispiel-Nummer")}
        placeholder={t("Example number (optional)", "Beispiel-Nummer (optional)")}
        value={example}
        onChange={(e) => setExample(e.target.value)}
        className={`${INPUT} w-44`}
      />
      <button
        type="button"
        onClick={run}
        disabled={retest.isPending}
        className="inline-flex items-center gap-1 rounded-md border border-border px-2 py-1 text-xs hover:bg-accent disabled:opacity-50"
      >
        <RotateCw className="h-3 w-3" aria-hidden />
        {t("Test again", "Erneut testen")}
      </button>
      {retest.isSuccess && (
        <span role="status" aria-live="polite" className="text-muted-foreground">
          {t("Being tested …", "Wird getestet …")}
        </span>
      )}
      {retest.isError && (
        <span role="status" aria-live="polite" style={{ color: "var(--status-warning)" }}>
          {refusalWords(refusal, t) ??
            t("That did not work. Please try again.", "Das hat nicht geklappt. Bitte noch einmal.")}
        </span>
      )}
    </span>
  );
}
