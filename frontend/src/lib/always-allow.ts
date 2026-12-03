import type { Approval } from "@/lib/hooks";

type Translate = (en: string, de: string) => string;

/** The web search scope the backend stores on a held `web_search` card. */
export const WEB_SEARCH_SCOPE = "search:web";

/** What "always allow" reads for a card scoped to one web host (or web
 *  search): the label of the choice and the sentence under it. null for a
 *  card without a scope, which keeps the plain "for me" wording. */
export function scopedAlwaysAllow(
  approval: Pick<Approval, "scope">,
  t: Translate,
): { label: string; help: string } | null {
  const scope = approval.scope;
  if (!scope) return null;
  if (scope === WEB_SEARCH_SCOPE) {
    return {
      label: t("Always allow web search", "Websuche immer erlauben"),
      help: t(
        "Only web searches, only for you, for this agent.",
        "Nur Websuchen, nur für dich, für diesen Agenten.",
      ),
    };
  }
  return {
    label: t(`Always allow ${scope}`, `${scope} immer erlauben`),
    help: t(
      "Only this host, only for you, for this agent.",
      "Nur dieser Host, nur für dich, für diesen Agenten.",
    ),
  };
}

/** A rule as the profile lists it: the tool, and for a web rule what it is
 *  limited to -- "fetch_url · example.com", "web_search · web search". */
export function allowRuleLabel(
  rule: { toolKey: string; scope?: string | null },
  t: Translate,
): string {
  if (!rule.scope) return rule.toolKey;
  const scope = rule.scope === WEB_SEARCH_SCOPE ? t("web search", "Websuche") : rule.scope;
  return `${rule.toolKey} · ${scope}`;
}
