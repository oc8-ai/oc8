// The rules a Copilot proposal sets, as the person confirms them: each with
// its status -- ⏳ still being checked, ✅ oc8 can check it, ⚠️ not understood or
// not checkable -- and "Verstanden als …", worded by the server from the rule
// itself (never the model's prose). Confirming the card is the person's
// acceptance; nothing here accepts a rule on its own. A record condition shows
// how oc8 checks it -- the read tool and the whole field it compares, never a
// value -- and an own action the proposal adds shows with its own check.
import { StatePill } from "@/components/guardrails/state-meta";
import type { BuilderOwnActionDTO, BuilderRuleDTO } from "@/lib/agent-builder-api";
import type { State } from "@/lib/guardrail-rules";
import { useLang, useT } from "@/lib/i18n";

const ICON: Record<string, string> = { pending: "⏳", checkable: "✅", uncheckable: "⚠️" };

type T = (en: string, de?: string) => string;

type Said = { de: string; en: string } | null | undefined;

function said(value: Said, lang: string): string | null {
  return value ? (lang === "de" ? value.de : value.en) : null;
}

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

function statusLabel(rule: BuilderRuleDTO, t: T, lang: string): string {
  if (unread(rule)) return unreadLabel(rule, t);
  if (overridden(rule)) {
    return t(
      "Overridden: changes on {system} stay off",
      "Überstimmt: Änderungen in {system} bleiben aus",
    ).replace("{system}", () => rule.connection ?? "");
  }
  if (rule.check === "checkable") return t("oc8 checks this", "oc8 prüft das");
  const why = said(rule.reasonWords, lang);
  if (why) return why;
  if (rule.check === "uncheckable") return t("oc8 cannot check this", "oc8 kann das nicht prüfen");
  return t("Still being checked", "Wird noch geprüft");
}

const STATES: ReadonlySet<string> = new Set(["auto", "approval", "never"]);

/** The state a read rule sets, as "Was darf er?" shows it; none for an
 *  unread rule or one that only limits. */
function stateOf(rule: BuilderRuleDTO): State | null {
  return rule.understoodAs && rule.state && STATES.has(rule.state) ? (rule.state as State) : null;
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

/** How oc8 checks a record condition: the read tool's label and the whole
 *  field, read before the call. */
function CheckPaths({ rule }: { rule: BuilderRuleDTO }) {
  const t = useT();
  if (!rule.checkPaths?.length) return null;
  return (
    <>
      {rule.checkPaths.map((path) => (
        <span
          key={`${path.readTool}:${path.field}`}
          className="block text-xs text-muted-foreground"
        >
          {t(
            "How oc8 checks it: reads “{field}” with {tool} before the call",
            "So prüft oc8 das: liest „{field}“ mit {tool} vor dem Aufruf",
          )
            .replace("{field}", () => path.field)
            .replace("{tool}", () => path.readToolLabel || path.readTool)}
        </span>
      ))}
    </>
  );
}

/** Every own action the proposal adds: the one exact call it is recognised
 *  by, with its own check. */
function OwnActions({ actions }: { actions: BuilderOwnActionDTO[] }) {
  const t = useT();
  const { lang } = useLang();
  const heading = t("Own actions", "Eigene Aktionen");
  return (
    <ul className="space-y-1" aria-label={heading}>
      {actions.map((action) => {
        const why = said(action.reasonWords, lang);
        const label =
          action.check === "checkable"
            ? t("oc8 recognises this call", "oc8 erkennt diesen Aufruf")
            : (why ?? t("Still being checked", "Wird noch geprüft"));
        return (
          <li key={action.id} className="flex gap-1.5">
            <span role="img" aria-label={label} title={label}>
              {ICON[action.check] ?? ICON.pending}
            </span>
            <span className="min-w-0">
              <span className="block">
                {t("Own action: {label}", "Eigene Aktion: {label}").replace(
                  "{label}",
                  () => action.label,
                )}
              </span>
              {said(action.understoodAs, lang) && (
                <span className="block text-xs text-muted-foreground">
                  {t("Understood as {text}", "Verstanden als {text}").replace(
                    "{text}",
                    () => said(action.understoodAs, lang) ?? "",
                  )}
                </span>
              )}
              {action.check !== "checkable" && (
                <span className="block text-xs text-status-warning">{label}</span>
              )}
            </span>
          </li>
        );
      })}
    </ul>
  );
}

export function ProposedRules({
  rules,
  removed = [],
  ownActions = [],
}: {
  rules: BuilderRuleDTO[];
  removed?: BuilderRuleDTO[];
  ownActions?: BuilderOwnActionDTO[];
}) {
  const t = useT();
  const { lang } = useLang();
  return (
    <div className="space-y-2">
      {ownActions.length > 0 && <OwnActions actions={ownActions} />}
      <ul className="space-y-1" aria-label={t("Proposed rules", "Vorgeschlagene Regeln")}>
        {rules.map((rule) => {
          const read = said(rule.understoodAs, lang);
          const old = rule.replaces
            ? (said(rule.replaces.understoodAs, lang) ?? rule.replaces.text ?? rule.id)
            : null;
          const state = stateOf(rule);
          return (
            <li key={rule.id} className="flex gap-1.5">
              <span
                role="img"
                aria-label={statusLabel(rule, t, lang)}
                title={statusLabel(rule, t, lang)}
              >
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
                <CheckPaths rule={rule} />
                {(!read ||
                  overridden(rule) ||
                  (rule.check !== "checkable" && rule.reasonWords)) && (
                  <span className="block text-xs text-status-warning">
                    {statusLabel(rule, t, lang)}
                  </span>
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
