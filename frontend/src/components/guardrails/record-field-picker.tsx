// "Feld aus dem Datensatz …": pick a field of the record a call of `tool`
// acts on, as a condition's field. It lists the system's record fields
// (`record-fields`, each with its check path). Without any, on a connection a
// capa created, it asks for an example number ("Beispiel-Nummer", and the
// kind of record when the system needs one), reads the example's field names
// and types (`record-sample`) and shows them as a tree -- never a value
// (owner decision D1). Only the one field the person clicks is read
// (`record-value`) and its value shown ("Wert im Beispiel: …"); another click
// replaces it. A generic connection has no such fallback, and a check path it
// lists pairs the read with the call by argument name only, so the person
// confirms the read reads the same kind of record.
import { useEffect, useMemo, useState } from "react";
import { Loader2 } from "lucide-react";
import { useLang, useT } from "@/lib/i18n";
import { codeWords } from "@/lib/guardrail-words";
import {
  setupError,
  useRecordCheckPath,
  useRecordFields,
  useRecordSample,
  useRecordValue,
} from "@/lib/guardrails-api";
import type {
  CheckPath,
  FieldOption,
  FieldRef,
  FieldType,
  RecordValue,
  SampleField,
} from "@/lib/guardrail-rules";

const INPUT =
  "h-8 rounded-md border border-input bg-transparent px-2 text-xs shadow-sm outline-none focus:ring-1 focus:ring-ring";

type T = (en: string, de: string) => string;

function typeLabel(type: FieldType | null, t: T): string {
  switch (type) {
    case "number":
      return t("number", "Zahl");
    case "text":
      return t("text", "Text");
    case "choice":
      return t("choice", "Auswahl");
    case "date":
      return t("date", "Datum");
    case "boolean":
      return t("yes/no", "ja/nein");
    default:
      return t("unknown", "unbekannt");
  }
}

/** An example id as typed: an integer when it is one, else the text. */
function exampleIdOf(text: string): string | number {
  const trimmed = text.trim();
  return /^-?\d{1,15}$/.test(trimmed) ? Number(trimmed) : trimmed;
}

function errorWords(error: unknown, t: T): string {
  const code = setupError(error)?.code;
  return (
    (code ? codeWords(code, t) : null) ??
    t("That did not work. Please try again.", "Das hat nicht geklappt. Bitte noch einmal.")
  );
}

/** The one read value, in the person's language. */
function valueText(found: RecordValue, lang: string, t: T): string {
  const { value } = found;
  if (value === null) return t("empty or not clear", "leer oder nicht eindeutig");
  if (typeof value === "boolean") return value ? t("yes", "ja") : t("no", "nein");
  if (typeof value === "number") {
    return new Intl.NumberFormat(lang === "de" ? "de-DE" : "en-US", {
      minimumFractionDigits: 2,
      maximumFractionDigits: 6,
    }).format(value);
  }
  return value;
}

export function RecordFieldPicker({
  agentId,
  connection,
  tool,
  capa,
  readToolLabel,
  onPick,
}: {
  agentId: string;
  connection: string;
  tool: string;
  /** A capa created the connection (`ConnectionActions.capa`). */
  capa: boolean;
  /** A read action's label by its tool, for the confirm line. */
  readToolLabel?: (readTool: string) => string | undefined;
  onPick: (ref: FieldRef, label: string, type: FieldType) => void;
}) {
  const t = useT();
  const fields = useRecordFields(agentId);
  const { mutate: listFields } = fields;
  useEffect(() => {
    listFields({ connection, tool });
  }, [listFields, connection, tool]);

  if (fields.isPending || fields.isIdle) {
    return (
      <div className="inline-flex items-center gap-1.5 text-xs text-muted-foreground">
        <Loader2 className="h-3 w-3 animate-spin" aria-hidden />
        {t("Looking for the record's fields …", "Felder des Datensatzes werden gesucht …")}
      </div>
    );
  }
  if (fields.isError) {
    return <p className="text-xs text-status-warning">{errorWords(fields.error, t)}</p>;
  }
  const options = fields.data ?? [];
  if (options.length > 0) {
    return (
      <SchemaFields options={options} capa={capa} readToolLabel={readToolLabel} onPick={onPick} />
    );
  }
  if (!capa) {
    return (
      <p className="text-xs text-muted-foreground">
        {t("Not available for this connection", "Für diese Verbindung hier nicht verfügbar")}
      </p>
    );
  }
  return <SampleFields agentId={agentId} connection={connection} tool={tool} onPick={onPick} />;
}

/** The record fields the system lists, each with its check path. */
function SchemaFields({
  options,
  capa,
  readToolLabel,
  onPick,
}: {
  options: FieldOption[];
  capa: boolean;
  readToolLabel?: (readTool: string) => string | undefined;
  onPick: (ref: FieldRef, label: string, type: FieldType) => void;
}) {
  const t = useT();
  const [confirmed, setConfirmed] = useState(capa);
  const readTools = useMemo(
    () => [
      ...new Set(
        options.map((o) => o.ref.checkPath?.readTool).filter((r): r is string => Boolean(r)),
      ),
    ],
    [options],
  );
  const reads = readTools.map((r) => readToolLabel?.(r) ?? r).join(", ");
  return (
    <div className="space-y-2">
      {!capa && (
        <label className="flex items-start gap-2 text-[11px] text-muted-foreground">
          <input
            type="checkbox"
            checked={confirmed}
            onChange={(e) => setConfirmed(e.target.checked)}
            className="mt-0.5"
          />
          <span>
            {t(
              "I confirm: {tool} reads the same kind of record this action acts on (oc8 pairs them by argument name only).",
              "Ich bestätige: {tool} liest dieselbe Art Datensatz, auf die diese Aktion wirkt (oc8 ordnet sie nur über den Namen des Arguments zu).",
            ).replace("{tool}", () => reads)}
          </span>
        </label>
      )}
      <ul className="space-y-1" aria-label={t("Fields of the record", "Felder des Datensatzes")}>
        {options.map((option) => (
          <li key={option.ref.checkPath?.field ?? option.label} className="flex items-center gap-2">
            <button
              type="button"
              disabled={!confirmed}
              onClick={() => onPick(option.ref, option.label, option.type)}
              className="rounded-md px-1.5 py-0.5 text-left text-xs text-primary hover:bg-accent disabled:cursor-not-allowed disabled:opacity-50"
            >
              {option.label}
            </button>
            <span className="font-mono text-[11px] text-muted-foreground">
              {option.ref.checkPath?.field}
            </span>
            <span className="text-[11px] text-muted-foreground">{typeLabel(option.type, t)}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}

/** The fallback: an example's field names and types as a tree, and the one
 *  value of the field the person clicks. */
function SampleFields({
  agentId,
  connection,
  tool,
  onPick,
}: {
  agentId: string;
  connection: string;
  tool: string;
  onPick: (ref: FieldRef, label: string, type: FieldType) => void;
}) {
  const t = useT();
  const { lang } = useLang();
  const basePath = useRecordCheckPath(agentId);
  const chosenPath = useRecordCheckPath(agentId);
  const sample = useRecordSample(agentId);
  const value = useRecordValue(agentId);
  const [entity, setEntity] = useState("");
  const [needsEntity, setNeedsEntity] = useState(false);
  const [example, setExample] = useState("");
  const [read, setRead] = useState<{ exampleId: string | number; entity?: string } | null>(null);
  const [keys, setKeys] = useState<SampleField[] | null>(null);
  const [chosen, setChosen] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const readSample = async () => {
    const exampleId = exampleIdOf(example);
    if (exampleId === "" || (needsEntity && !entity.trim())) return;
    setError(null);
    setKeys(null);
    setChosen(null);
    value.reset();
    const named = entity.trim() || undefined;
    let cp: CheckPath;
    try {
      cp = await basePath.mutateAsync({ connection, tool, entity: named });
    } catch (e) {
      if (setupError(e)?.code === "entity_required") setNeedsEntity(true);
      setError(errorWords(e, t));
      return;
    }
    try {
      setKeys(await sample.mutateAsync({ connection, checkPath: cp, exampleId }));
      setRead({ exampleId, entity: named });
    } catch (e) {
      setError(errorWords(e, t));
    }
  };

  const choose = async (key: SampleField) => {
    if (!read) return;
    setError(null);
    setChosen(key.path);
    value.reset();
    let cp: CheckPath;
    try {
      cp = await chosenPath.mutateAsync({ connection, tool, entity: read.entity, field: key.path });
    } catch (e) {
      setError(errorWords(e, t));
      return;
    }
    onPick({ source: "record", checkPath: cp }, key.path, key.type ?? "text");
    value.mutate(
      {
        connection,
        checkPath: cp,
        exampleId: read.exampleId,
        boolean: key.type === "boolean",
      },
      { onError: (e) => setError(errorWords(e, t)) },
    );
  };

  const busy = basePath.isPending || sample.isPending;
  return (
    <div className="space-y-2 text-xs">
      <p className="text-muted-foreground">
        {t(
          "This system lists no fields. Name an example record: oc8 shows its field names and types, and only the value of the field you choose.",
          "Dieses System nennt keine Felder. Nenne einen Beispiel-Datensatz: oc8 zeigt seine Feldnamen und Arten, und nur den Wert des Feldes, das du wählst.",
        )}
      </p>
      <form
        className="flex flex-wrap items-center gap-2"
        onSubmit={(e) => {
          e.preventDefault();
          void readSample();
        }}
      >
        {needsEntity && (
          <input
            aria-label={t("Kind of record", "Datensatz-Art")}
            placeholder={t(
              "Kind of record, e.g. account.move",
              "Datensatz-Art, z. B. account.move",
            )}
            value={entity}
            onChange={(e) => setEntity(e.target.value)}
            className={`${INPUT} w-48`}
          />
        )}
        <input
          aria-label={t("Example number", "Beispiel-Nummer")}
          placeholder={t("Example number", "Beispiel-Nummer")}
          value={example}
          onChange={(e) => setExample(e.target.value)}
          className={`${INPUT} w-32`}
        />
        <button
          type="submit"
          disabled={busy || !example.trim() || (needsEntity && !entity.trim())}
          className="rounded-md border border-border px-2 py-1 text-xs hover:bg-accent disabled:opacity-50"
        >
          {t("Read example", "Beispiel lesen")}
        </button>
        {busy && <Loader2 className="h-3 w-3 animate-spin text-muted-foreground" aria-hidden />}
      </form>
      {error && <p className="text-status-warning">{error}</p>}
      {keys && keys.length === 0 && (
        <p className="text-muted-foreground">
          {t(
            "The example has no fields oc8 can show.",
            "Das Beispiel hat keine Felder, die oc8 zeigen kann.",
          )}
        </p>
      )}
      {keys && keys.length > 0 && (
        <ul
          aria-label={t("Fields of the example", "Felder des Beispiels")}
          className="max-h-60 space-y-0.5 overflow-y-auto rounded-md border border-border/70 p-1.5"
        >
          {keys.map((key) => {
            const depth = key.path.split(".").length - 1;
            const name = key.path.split(".").slice(-1)[0];
            return (
              <li
                key={key.path}
                className="flex items-center gap-2"
                style={{ paddingLeft: `${depth * 0.75}rem` }}
              >
                <button
                  type="button"
                  aria-label={key.path}
                  aria-pressed={chosen === key.path}
                  onClick={() => void choose(key)}
                  className="rounded-md px-1.5 py-0.5 font-mono text-[11px] hover:bg-accent aria-pressed:bg-primary/15"
                >
                  {name}
                </button>
                <span className="text-[11px] text-muted-foreground">{typeLabel(key.type, t)}</span>
              </li>
            );
          })}
        </ul>
      )}
      {chosen && value.isPending && (
        <Loader2 className="h-3 w-3 animate-spin text-muted-foreground" aria-hidden />
      )}
      {chosen && value.data && value.data.path === chosen && (
        <p data-testid="record-value">
          {t("Value in the example: {value}", "Wert im Beispiel: {value}").replace("{value}", () =>
            valueText(value.data, lang, t),
          )}
        </p>
      )}
    </div>
  );
}
