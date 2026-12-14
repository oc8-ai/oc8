// A stage's condition as field, comparison and value, written in the syntax
// the server reads (`$.stages.rate.result.amount > 5000`, `$.region == "EU"`).
// A condition the builder would not write back exactly as it is stays text,
// unchanged; "Use builder" takes it over once it can be read.

import { useState } from "react";

import {
  builderCondition,
  CONDITION_OPERATORS,
  conditionWithValue,
  parseCondition,
  serializeCondition,
  type ConditionParts,
} from "@/components/flows/flow-draft";
import type { DataGroup } from "@/components/flows/inspector/data-groups";
import { FIELD } from "@/components/flows/inspector/fields";
import { useT } from "@/lib/i18n";

/** The field picker's choice for "a start data field typed in". */
const OTHER = "__other__";

export function ConditionBuilder({
  condition,
  groups,
  onChange,
}: {
  condition: string;
  /** What the condition may compare (`availableData` with `condition`). */
  groups: DataGroup[];
  onChange: (condition: string) => void;
}) {
  const t = useT();
  const parts = builderCondition(condition);
  const [asText, setAsText] = useState(() => condition !== "" && parts === null);
  // Why the builder handed over to the text, if it did.
  const [handedOver, setHandedOver] = useState(false);
  const known = groups.flatMap((g) => g.fields.map((f) => f.path));
  const [typedField, setTypedField] = useState(
    () => !!parts && !known.includes(parts.path) && !parts.path.startsWith("stages."),
  );
  // A value compared as text (loaded quoted) stays text when edited; only a
  // bare value (or a new one) becomes a number when it reads as one.
  const [comparesText, setComparesText] = useState(() => !!parts?.quote && parts.value !== "");

  // Undone (or loaded) to something the builder cannot show: as text, and it
  // stays text while it is typed into, even once the builder could read it.
  const showText = asText || (condition !== "" && parts === null);
  if (showText && !asText) setAsText(true);
  if (showText) {
    const readable = condition === "" || parseCondition(condition) !== null;
    return (
      <div className="grid gap-1.5">
        <input
          aria-label={t("Condition", "Bedingung")}
          value={condition}
          placeholder="$.budget_eur > 1000"
          onChange={(e) => onChange(e.target.value)}
          className={`${FIELD} font-mono text-xs`}
        />
        <button
          type="button"
          disabled={!readable}
          onClick={() => {
            const read = parseCondition(condition);
            if (read) onChange(serializeCondition(read));
            setTypedField(!!read && !known.includes(read.path) && !read.path.startsWith("stages."));
            setComparesText(!!read?.quote && read.value !== "");
            setHandedOver(false);
            setAsText(false);
          }}
          className="justify-self-start rounded-md border border-border px-2 py-0.5 text-xs disabled:opacity-50"
        >
          {t("Use builder", "Baukasten nutzen")}
        </button>
        {handedOver && (
          <span className="text-[11px] text-muted-foreground">
            {t(
              "A value with both ' and \" fits no quote: edit it here.",
              "Ein Wert mit ' und \" passt in keine Anführungszeichen: Bearbeite ihn hier.",
            )}
          </span>
        )}
        {!readable && !handedOver && (
          <span className="text-[11px] text-muted-foreground">
            {t(
              "The builder can take it once it reads $.<field> <comparison> <value>.",
              "Der Baukasten übernimmt sie, sobald sie $.<feld> <vergleich> <wert> lautet.",
            )}
          </span>
        )}
      </div>
    );
  }

  // Empty: nothing compared yet; a field picked starts at "= empty text".
  const current: ConditionParts = parts ?? { path: "", op: "==", value: "", quote: '"' };
  const write = (next: ConditionParts) => onChange(next.path ? serializeCondition(next) : "");
  const fieldValue = typedField ? OTHER : current.path;
  const stale = current.path && !typedField && !known.includes(current.path);

  return (
    <div className="grid gap-1.5">
      <select
        aria-label={t("Condition field", "Bedingung Feld")}
        value={fieldValue}
        onChange={(e) => {
          const v = e.target.value;
          setTypedField(v === OTHER);
          if (v !== OTHER) write({ ...current, path: v });
        }}
        className={`${FIELD} text-xs`}
      >
        <option value="">{t("Always (no condition)", "Immer (keine Bedingung)")}</option>
        {stale && <option value={current.path}>{current.path}</option>}
        {groups.map((g) =>
          g.fields.length === 0 ? null : (
            <optgroup key={g.key} label={g.name}>
              {g.fields.map((f) => (
                <option key={f.path} value={f.path}>
                  {`${g.name} › ${f.field}`}
                </option>
              ))}
            </optgroup>
          ),
        )}
        <option value={OTHER}>{t("A start data field…", "Ein Startdaten-Feld…")}</option>
      </select>
      {typedField && (
        <input
          aria-label={t("Condition start data field", "Bedingung Startdaten-Feld")}
          value={current.path}
          placeholder={t("e.g. budget_eur", "z. B. budget_eur")}
          onChange={(e) => write({ ...current, path: e.target.value.replace(/\s/g, "") })}
          className={`${FIELD} font-mono text-xs`}
        />
      )}
      {current.path && (
        <div className="flex min-w-0 gap-1.5">
          <select
            aria-label={t("Condition comparison", "Bedingung Vergleich")}
            value={current.op}
            onChange={(e) => write({ ...current, op: e.target.value })}
            className={`${FIELD} w-16 shrink-0 text-xs`}
          >
            {CONDITION_OPERATORS.map(({ op, sign }) => (
              <option key={op} value={op}>
                {sign}
              </option>
            ))}
          </select>
          <input
            aria-label={t("Condition value", "Bedingung Wert")}
            value={current.value}
            placeholder={t("number or text", "Zahl oder Text")}
            onChange={(e) => {
              const value = e.target.value;
              const next = conditionWithValue(current, value, { asText: comparesText });
              if (next !== null) {
                onChange(next);
                return;
              }
              // No quote holds it: the text takes it as typed, to be fixed there.
              onChange(serializeCondition({ ...current, value, quote: '"' }));
              setHandedOver(true);
              setAsText(true);
            }}
            className={`${FIELD} w-0 min-w-0 flex-1 text-xs`}
          />
        </div>
      )}
      <button
        type="button"
        onClick={() => setAsText(true)}
        className="justify-self-start text-[11px] text-muted-foreground underline-offset-2 hover:text-foreground hover:underline"
      >
        {t("Edit as text", "Als Text bearbeiten")}
      </button>
    </div>
  );
}
