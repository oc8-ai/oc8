// What the "Was darf er?" parts share besides components: a state's words,
// icon and colour, and the "Gilt für" choices.
import { Check, Hand, X, type LucideIcon } from "lucide-react";
import type { ActionKind, ConnectionActions, RuleScope, State } from "@/lib/guardrail-rules";

export type T = (en: string, de: string) => string;

export const STATE_COLOR: Record<State, string> = {
  auto: "var(--status-running)",
  approval: "var(--status-warning)",
  never: "var(--status-error)",
};

export const STATE_ICON: Record<State, LucideIcon> = { auto: Check, approval: Hand, never: X };

export const STATES: readonly State[] = ["auto", "approval", "never"];

export function stateLabel(state: State, t: T): string {
  switch (state) {
    case "auto":
      return t("On its own", "Selbstständig");
    case "approval":
      return t("With approval", "Mit Freigabe");
    case "never":
      return t("Never", "Nie");
  }
}

/** A scope without empty keys, as a stable `Select` value. */
export function scopeKey(scope: RuleScope): string {
  return JSON.stringify([
    scope.connection ?? null,
    scope.tool ?? null,
    scope.kind ?? null,
    [...(scope.exceptTools ?? [])].sort(),
    scope.ownAction ?? null,
  ]);
}

export interface ScopeChoice {
  key: string;
  label: string;
  scope: RuleScope;
}

function kindLabel(kind: ActionKind, t: T): string {
  switch (kind) {
    case "outward":
      return t("Everything that goes outward", "Alles, was nach außen geht");
    case "change":
      return t("Everything that changes something", "Alles, was etwas ändert");
    case "delete":
      return t("Everything that deletes", "Alles, was löscht");
    case "write":
      return t("Everything that writes", "Alles, was schreibt");
    case "read":
      return t("Everything that reads", "Alles, was liest");
  }
}

/** "Alle Aktionen von {system}". */
export function allOf(system: string, t: T): string {
  return t("Every action of {system}", "Alle Aktionen von {system}").replace("{system}", system);
}

/** The "Gilt für" choices of a rule on `base`: this action, every action of
 *  its system, the kinds (outward, change, delete; on the system when the
 *  rule has one), every action -- plus `base` itself when it is none of
 *  these. */
export function scopeChoices(
  base: RuleScope,
  catalog: readonly ConnectionActions[],
  t: T,
): ScopeChoice[] {
  const conn = catalog.find((c) => c.connection === base.connection);
  const system = conn?.label ?? base.connection ?? "";
  const out: ScopeChoice[] = [];
  if (base.connection && base.tool) {
    out.push({
      key: "",
      label: t("This action", "Diese Aktion"),
      scope: { connection: base.connection, tool: base.tool },
    });
  }
  if (base.connection) {
    out.push({ key: "", label: allOf(system, t), scope: { connection: base.connection } });
  }
  for (const kind of ["outward", "change", "delete"] as const) {
    const scope: RuleScope = base.connection ? { connection: base.connection, kind } : { kind };
    out.push({ key: "", label: kindLabel(kind, t), scope });
  }
  out.push({ key: "", label: t("Every action", "Alle Aktionen"), scope: {} });
  const withKeys = out.map((c) => ({ ...c, key: scopeKey(c.scope) }));
  if (!withKeys.some((c) => c.key === scopeKey(base))) {
    withKeys.unshift({ key: scopeKey(base), label: scopeLabel(base, catalog, t), scope: base });
  }
  return withKeys;
}

/** The choices of the free-text field: every action, the kinds, and every
 *  system. */
export function freeTextChoices(catalog: readonly ConnectionActions[], t: T): ScopeChoice[] {
  const out: ScopeChoice[] = [
    { key: "", label: t("Every action", "Alle Aktionen"), scope: {} },
    ...(["outward", "change", "delete"] as const).map((kind) => ({
      key: "",
      label: kindLabel(kind, t),
      scope: { kind } as RuleScope,
    })),
    ...catalog.map((c) => ({
      key: "",
      label: allOf(c.label, t),
      scope: { connection: c.connection } as RuleScope,
    })),
  ];
  return out.map((c) => ({ ...c, key: scopeKey(c.scope) }));
}

/** A scope in words ("Mail senden", "Alles, was löscht (Odoo)"). */
export function scopeLabel(scope: RuleScope, catalog: readonly ConnectionActions[], t: T): string {
  const conn = catalog.find((c) => c.connection === scope.connection);
  const system = conn?.label ?? scope.connection ?? "";
  let text: string;
  if (scope.tool) {
    // An own action by its own label, never its generic tool's.
    const own = scope.ownAction
      ? conn?.actions.find((a) => a.ownActionId === scope.ownAction)
      : undefined;
    text =
      own?.label ??
      conn?.actions.find((a) => a.tool === scope.tool && !a.ownActionId)?.label ??
      scope.tool;
  } else if (scope.kind) {
    text = scope.connection ? `${kindLabel(scope.kind, t)} (${system})` : kindLabel(scope.kind, t);
  } else if (scope.connection) {
    text = allOf(system, t);
  } else {
    text = t("Every action", "Alle Aktionen");
  }
  const except = scope.exceptTools ?? [];
  if (except.length > 0) {
    const names = except.map((tool) => conn?.actions.find((a) => a.tool === tool)?.label ?? tool);
    text = `${text} ${t("except", "außer")} ${names.join(", ")}`;
  }
  return text;
}
