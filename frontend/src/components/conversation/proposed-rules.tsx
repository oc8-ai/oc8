// The rules a Copilot proposal sets, as the person confirms them: each with
// its status -- ⏳ still being checked, ✅ oc8 can check it, ⚠️ not understood or
// not checkable -- and "Verstanden als …", worded by the server from the rule
// itself (never the model's prose). Confirming the card is the person's
// acceptance; nothing here accepts a rule on its own.
import { StatePill } from "@/components/guardrails/state-meta";
import type { BuilderRuleDTO } from "@/lib/agent-builder-api";
import type { State } from "@/lib/guardrail-rules";
import { useLang, useT } from "@/lib/i18n";

const ICON: Record<string, string> = { pending: "⏳", checkable: "✅", uncheckable: "⚠️" };

type T = (en: string, de?: string) => string;

/** What really happens to a rule nobody could read yet: its scope needs
 *  approval for everything until it is clarified (`evaluate`). */
function unreadLabel(rule: BuilderRuleDTO, t: T): string {
  const system = rule.tool ? `${rule.connection ?? ""} · ${rule.tool}` : (rule.connection ?? "");
  return t(
    "Until it is clarified, everything on {system} needs approval",
    "Bis es geklärt ist, braucht {system} für alles eine Freigabe",
  ).replace("{system}", () => system);
}

function unread(rule: BuilderRuleDTO): boolean {
  return (
    !rule.understoodAs &&
    (rule.reason === "not_understood" || rule.reason === "interpreter_unavailable")
  );
}

/** Overridden only for a rule that was read: an unread one holds its system
 *  at approval anyway, which its own label says more precisely. */
function overridden(rule: BuilderRuleDTO): boolean {
  return !!rule.overridden && !unread(rule);
}

function statusLabel(rule: BuilderRuleDTO, t: T): string {
  if (unread(rule)) return unreadLabel(rule, t);
  if (overridden(rule)) {
    return t(
      "Overridden: changes on {system} stay off",
      "Überstimmt: Änderungen in {system} bleiben aus",
    ).replace("{system}", () => rule.connection ?? "");
  }
  if (rule.check === "checkable") return t("oc8 checks this", "oc8 prüft das");
  if (rule.check === "uncheckable") return t("oc8 cannot check this", "oc8 kann das nicht prüfen");
  return t("Still being checked", "Wird noch geprüft");
}

const STATES: ReadonlySet<string> = new Set(["auto", "approval", "never"]);

/** The state a read rule sets, as "Was darf er?" shows it; none for an
 *  unread rule or one that only limits. */
function stateOf(rule: BuilderRuleDTO): State | null {
  return rule.understoodAs && rule.state && STATES.has(rule.state) ? (rule.state as State) : null;
}

type Said = { de: string; en: string } | null | undefined;

function said(value: Said, lang: string): string | null {
  return value ? (lang === "de" ? value.de : value.en) : null;
}

/** Every rule the proposal removes, under "Wird entfernt" -- the person sees
 *  each one, as it reads today, before confirming. */
function RemovedRules({ rules }: { rules: BuilderRuleDTO[] }) {
  const t = useT();
  const { lang } = useLang();
  const heading = t("Removed", "Wird entfernt");
  return (
    <div>
      <div className="text-xs font-medium text-status-warning">{heading}</div>
      <ul className="space-y-1" aria-label={heading}>
        {rules.map((rule) => (
          <li key={rule.id} className="line-through decoration-muted-foreground">
            {said(rule.understoodAs, lang) ?? rule.text ?? rule.id}
          </li>
        ))}
      </ul>
    </div>
  );
}

export function ProposedRules({
  rules,
  removed = [],
}: {
  rules: BuilderRuleDTO[];
  removed?: BuilderRuleDTO[];
}) {
  const t = useT();
  const { lang } = useLang();
  return (
    <div className="space-y-2">
      <ul className="space-y-1" aria-label={t("Proposed rules", "Vorgeschlagene Regeln")}>
        {rules.map((rule) => {
          const read = said(rule.understoodAs, lang);
          const old = rule.replaces
            ? (said(rule.replaces.understoodAs, lang) ?? rule.replaces.text ?? rule.id)
            : null;
          const state = stateOf(rule);
          return (
            <li key={rule.id} className="flex gap-1.5">
              <span role="img" aria-label={statusLabel(rule, t)} title={statusLabel(rule, t)}>
                {overridden(rule) ? "⚠️" : (ICON[rule.check] ?? ICON.pending)}
              </span>
              <span className="min-w-0">
                {old && (
                  <span className="block text-xs text-status-warning">
                    {t("Replaces: {text}", "Ersetzt: {text}").replace("{text}", () => old)}
                  </span>
                )}
                <span className="flex flex-wrap items-center gap-1.5">
                  {rule.text && <span>{rule.text}</span>}
                  {state && <StatePill state={state} />}
                </span>
                {read && (
                  <span className="block text-xs text-muted-foreground">
                    {t("Understood as {text}", "Verstanden als {text}").replace(
                      "{text}",
                      () => read,
                    )}
                  </span>
                )}
                {(!read || overridden(rule)) && (
                  <span className="block text-xs text-status-warning">{statusLabel(rule, t)}</span>
                )}
              </span>
            </li>
          );
        })}
      </ul>
      {removed.length > 0 && <RemovedRules rules={removed} />}
    </div>
  );
}
