// The rules a Copilot proposal sets, as the person confirms them: each with
// its status -- ⏳ still being checked, ✅ oc8 can check it, ⚠️ not understood or
// not checkable -- and "Verstanden als …", worded by the server from the rule
// itself (never the model's prose). Confirming the card is the person's
// acceptance; nothing here accepts a rule on its own.
import type { BuilderRuleDTO } from "@/lib/agent-builder-api";
import { useLang, useT } from "@/lib/i18n";

const ICON: Record<string, string> = { pending: "⏳", checkable: "✅", uncheckable: "⚠️" };

function statusLabel(rule: BuilderRuleDTO, t: (en: string, de?: string) => string): string {
  if (rule.check === "checkable") return t("oc8 checks this", "oc8 prüft das");
  if (rule.check === "uncheckable") {
    return rule.reason === "not_understood"
      ? t("Not understood -- it will not take effect", "Nicht verstanden -- gilt so nicht")
      : t("oc8 cannot check this", "oc8 kann das nicht prüfen");
  }
  return t("Still being checked", "Wird noch geprüft");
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
          return (
            <li key={rule.id} className="flex gap-1.5">
              <span role="img" aria-label={statusLabel(rule, t)} title={statusLabel(rule, t)}>
                {ICON[rule.check] ?? ICON.pending}
              </span>
              <span className="min-w-0">
                {old && (
                  <span className="block text-xs text-status-warning">
                    {t("Replaces: {text}", "Ersetzt: {text}").replace("{text}", () => old)}
                  </span>
                )}
                {rule.text && <span className="block">{rule.text}</span>}
                {read ? (
                  <span className="block text-xs text-muted-foreground">
                    {t("Understood as: {text}", "Verstanden als: {text}").replace(
                      "{text}",
                      () => read,
                    )}
                  </span>
                ) : (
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
