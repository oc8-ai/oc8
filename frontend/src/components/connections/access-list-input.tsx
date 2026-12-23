import { type ReactNode, useId, useRef, useState } from "react";
import { resolveTranslation, useLang, useT } from "@/lib/i18n";
import {
  MAX_ENTRIES,
  MAX_ENTRY_LENGTH,
  entryNameProblem,
  formatAccessList,
  parseAccessList,
} from "./access-list";
import { type LoginField, loginFieldLabel } from "./login-fields";
import { fill } from "./texts";

const HINT = "text-xs text-amber-600 dark:text-amber-400";
const BUTTON =
  "rounded-md border border-border px-3 py-1.5 text-xs text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50";
const ROW = "grid grid-cols-[minmax(0,1fr)_minmax(0,11rem)] items-center gap-2";

type Problem = "empty" | "too_long" | "pattern" | "listed" | "full";

/** An `access_list` field's control: one row per entry with its level, and
 *  under "Other" the entries only known by their technical name. A group of
 *  controls, so a form must not wrap it in a `<label>` (`isFieldGroup`). */
export function AccessListInput({
  field,
  value,
  onChange,
  disabled,
  className = "",
  "aria-describedby": describedBy,
}: {
  field: Pick<LoginField, "label" | "label_translations" | "levels" | "entries" | "preselect">;
  value: string;
  onChange: (value: string) => void;
  disabled?: boolean;
  /** The form's own style of a control. */
  className?: string;
  "aria-describedby"?: string;
}) {
  const t = useT();
  const { lang } = useLang();
  const id = useId();
  const group = useRef<HTMLDivElement>(null);
  const nameInput = useRef<HTMLInputElement>(null);
  const levels = field.levels ?? [];
  const entries = field.entries ?? [];
  const parsed = parseAccessList(value);
  const list = parsed ?? new Map<string, string>();
  const isDeclared = (name: string) => entries.some((entry) => entry.key === name);

  // Rows under "Other" set to "No access": they stay until the form closes,
  // so a wrong choice can be undone and the focus is not lost.
  const [emptied, setEmptied] = useState<string[]>([]);
  const others = [...new Set([...list.keys(), ...emptied])]
    .filter((name) => !isDeclared(name))
    .sort();

  const [name, setName] = useState("");
  const [newLevel, setNewLevel] = useState("");
  const [problem, setProblem] = useState<Problem | null>(null);

  // An edit never applies the preselection by itself; here a person asks for it.
  const nothingChosen = list.size === 0 && !disabled;
  const suggestion = (nothingChosen && parseAccessList(field.preselect ?? "")) || null;
  const fillIn = (suggested: ReadonlyMap<string, string>) => {
    setProblem(null);
    onChange(formatAccessList(suggested));
    // The button goes away with the empty list.
    group.current?.querySelector("select")?.focus();
  };

  const setLevel = (entry: string, level: string): boolean => {
    if (level && !list.has(entry) && list.size >= MAX_ENTRIES) {
      setProblem("full");
      return false;
    }
    const next = new Map(list);
    if (level) next.set(entry, level);
    else next.delete(entry);
    if (!level && !isDeclared(entry)) setEmptied((current) => [...current, entry]);
    setProblem(null);
    onChange(formatAccessList(next));
    return true;
  };

  const add = () => {
    const entry = name.trim();
    const refused =
      entryNameProblem(entry) ?? (isDeclared(entry) || list.has(entry) ? "listed" : null);
    if (refused) {
      setProblem(refused);
      nameInput.current?.focus();
      return;
    }
    if (!setLevel(entry, newLevel || (levels[0]?.key ?? ""))) return;
    setName("");
    setNewLevel("");
    nameInput.current?.focus();
  };

  const problemText = (what: Problem): string => {
    switch (what) {
      case "empty":
        return t("Enter a name first.", "Gib zuerst einen Namen ein.");
      case "too_long":
        return fill(
          t(
            "A name may have at most {count} characters.",
            "Ein Name darf höchstens {count} Zeichen haben.",
          ),
          { count: String(MAX_ENTRY_LENGTH) },
        );
      case "pattern":
        return t(
          "Use only lower-case letters, digits and underscores, with single dots between the parts.",
          "Verwende nur Kleinbuchstaben, Ziffern und Unterstriche, mit einzelnen Punkten zwischen den Teilen.",
        );
      case "listed":
        return t("This name is already in the list.", "Dieser Name steht schon in der Liste.");
      case "full":
        return fill(
          t(
            "At most {count} entries can have access.",
            "Höchstens {count} Einträge können Zugriff haben.",
          ),
          { count: String(MAX_ENTRIES) },
        );
    }
  };

  const levelOptions = levels.map((level) => (
    <option key={level.key} value={level.key}>
      {resolveTranslation(level.label, level.label_translations, lang)}
    </option>
  ));

  const row = (entry: string, rowId: string, label: ReactNode, help?: string) => {
    const level = list.get(entry) ?? "";
    return (
      <div key={entry} className={ROW}>
        <div className="min-w-0">
          <label htmlFor={rowId} className="block break-words text-sm text-foreground">
            {label}
          </label>
          {help && (
            <p id={`${rowId}-help`} className="text-xs text-muted-foreground">
              {help}
            </p>
          )}
        </div>
        <select
          id={rowId}
          value={level}
          disabled={disabled}
          aria-describedby={help ? `${rowId}-help` : undefined}
          onChange={(event) => setLevel(entry, event.target.value)}
          className={className}
        >
          <option value="">{t("No access", "Kein Zugriff")}</option>
          {level && !levels.some((known) => known.key === level) && (
            <option value={level}>
              {fill(t("{level} (no longer offered)", "{level} (nicht mehr angeboten)"), { level })}
            </option>
          )}
          {levelOptions}
        </select>
      </div>
    );
  };

  // "full" is about the list as a whole, the others about the typed name.
  const nameRefused = problem !== null && problem !== "full";
  const hint = problem !== null || name.trim() !== "";

  return (
    <div
      ref={group}
      role="group"
      aria-label={loginFieldLabel(field, lang)}
      aria-describedby={
        [describedBy, nothingChosen && `${id}-nothing`].filter(Boolean).join(" ") || undefined
      }
      className="space-y-2 rounded-md border border-border p-3"
    >
      {parsed === null && (
        <p role="alert" className={HINT}>
          {t(
            "The stored choice could not be read, so no access is shown. Choose again to replace it.",
            "Die gespeicherte Auswahl konnte nicht gelesen werden, deshalb wird kein Zugriff angezeigt. Wähle neu, um sie zu ersetzen.",
          )}
        </p>
      )}
      {nothingChosen && (
        <div className="flex flex-wrap items-center gap-2">
          <p id={`${id}-nothing`} className={HINT}>
            {t(
              "Nothing is allowed until you choose something here.",
              "Solange du hier nichts wählst, ist nichts erlaubt.",
            )}
          </p>
          {suggestion !== null && suggestion.size > 0 && (
            <button type="button" onClick={() => fillIn(suggestion)} className={BUTTON}>
              {t("Use the suggested selection", "Vorschlag übernehmen")}
            </button>
          )}
        </div>
      )}
      {entries.map((entry, index) =>
        row(
          entry.key,
          `${id}-entry-${index}`,
          resolveTranslation(entry.label, entry.label_translations, lang),
          entry.help && resolveTranslation(entry.help, entry.help_translations, lang),
        ),
      )}
      <div
        role="group"
        aria-labelledby={`${id}-other`}
        className="space-y-2 border-t border-border pt-2"
      >
        <p id={`${id}-other`} className="text-xs font-medium text-muted-foreground">
          {t("Other", "Weitere")}
        </p>
        {others.map((entry) =>
          row(entry, `${id}-other-${entry}`, <span className="font-mono text-xs">{entry}</span>),
        )}
        <div className={ROW}>
          <input
            ref={nameInput}
            type="text"
            value={name}
            disabled={disabled}
            autoComplete="off"
            autoCapitalize="none"
            spellCheck={false}
            aria-label={t("Technical name", "Technischer Name")}
            aria-invalid={nameRefused || undefined}
            aria-describedby={hint ? `${id}-hint` : undefined}
            placeholder={t("Technical name", "Technischer Name")}
            onChange={(event) => {
              setName(event.target.value);
              setProblem(null);
            }}
            onKeyDown={(event) => {
              // Enter adds the name; it must not save the form without it.
              if (event.key !== "Enter" || event.nativeEvent.isComposing) return;
              event.preventDefault();
              add();
            }}
            className={className}
          />
          <select
            value={newLevel || (levels[0]?.key ?? "")}
            disabled={disabled}
            aria-label={t("Level for the new name", "Stufe für den neuen Namen")}
            onChange={(event) => setNewLevel(event.target.value)}
            className={className}
          >
            {levelOptions}
          </select>
        </div>
        {problem !== null ? (
          <p id={`${id}-hint`} role="alert" className={HINT}>
            {problemText(problem)}
          </p>
        ) : (
          hint && (
            <p id={`${id}-hint`} className="text-xs text-muted-foreground">
              {t(
                "This name is not in the list yet. Choose “Add” to include it.",
                "Dieser Name steht noch nicht in der Liste. Wähle „Hinzufügen“, um ihn aufzunehmen.",
              )}
            </p>
          )
        )}
        <button type="button" onClick={add} disabled={disabled} className={BUTTON}>
          {t("Add", "Hinzufügen")}
        </button>
      </div>
    </div>
  );
}
