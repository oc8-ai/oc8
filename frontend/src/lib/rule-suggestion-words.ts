// A rule suggestion in words, for the banner under "Was darf er?" (and the
// approval card): what the approvals were, what the rule would do, who
// approved. The proposal mirrors the backend's
// `copilot/guardrail_words.suggestion_words`. Only `valueKind` "eur" is
// money ("1.940 €"); every other value is a plain number ("1.940"), as the
// rules' own test evidence (`formatTestEvidence`).
import { euro, formatNumber } from "@/lib/guardrail-rules";
import type { RuleSuggestion } from "@/lib/guardrails-api";

type T = (en: string, de: string) => string;

export interface SuggestionText {
  heading: string;
  evidence: string;
  proposal: string;
  /** Empty when nobody is counted. */
  approvers: string;
}

function value(n: number, s: RuleSuggestion, lang: "de" | "en"): string {
  return s.valueKind === "eur" ? euro(n, lang === "de") : formatNumber(n, lang);
}

function times(n: number): string {
  return `${n}×`;
}

/** `s` in words. The viewer's own approvals always read "du"/"you", named
 *  or not (`viewerName` is accepted for callers that know it, and not
 *  needed: the server marks them `you`). */
export function suggestionText(
  s: RuleSuggestion,
  t: T,
  lang: "de" | "en",
  viewerName?: string,
): SuggestionText {
  const [open, close] = lang === "de" ? ["„", "“"] : ["“", "”"];
  const action = s.ownActionLabel || s.toolLabel || s.tool;
  const outward = s.tier === "outward" ? ` ${t("(outward)", "(nach außen)")}` : "";
  const what = `${open}${action}${close}${outward} (${s.connectionLabel || s.connection})`;

  let evidence = t("approved {n}", "{n} freigegeben").replace("{n}", times(s.approved));
  if (s.pattern === "up_to") {
    if (s.highestApproved !== null) {
      evidence += t(", all below {v}", ", alle unter {v}").replace(
        "{v}",
        value(s.highestApproved, s, lang),
      );
    }
    if (s.rejected > 0) {
      evidence +=
        s.lowestRejected !== null
          ? t(" – rejected {n} at {v}", " – {n} abgelehnt bei {v}")
              .replace("{n}", times(s.rejected))
              .replace("{v}", value(s.lowestRejected, s, lang))
          : t(" – rejected {n}", " – {n} abgelehnt").replace("{n}", times(s.rejected));
    }
  } else if (s.rejected === 0) {
    evidence += t(", never rejected", ", nie abgelehnt");
  }

  let proposal: string;
  if (s.pattern !== "up_to" || s.bound === null) {
    proposal = t("→ From now on on its own?", "→ Künftig selbstständig?");
  } else if (s.change === "raise_bound" && s.oldBound !== null) {
    proposal = t("→ Raise the limit from {old} to {new}?", "→ Grenze von {old} auf {new} anheben?")
      .replace("{old}", value(s.oldBound, s, lang))
      .replace("{new}", value(s.bound, s, lang));
  } else {
    proposal = t(
      "→ From now on on its own up to {v}, above that with approval?",
      "→ Künftig bis {v} selbstständig, darüber mit Freigabe?",
    ).replace("{v}", value(s.bound, s, lang));
  }

  const people = s.approvers.map((a) => {
    const who = a.you ? t("you", "du") : (a.name ?? t("others", "weitere"));
    return `${who} (${times(a.count)})`;
  });
  if (s.others > 0) people.push(`${t("others", "weitere")} (${times(s.others)})`);
  const approvers = people.length
    ? `${t("Approved by:", "Freigegeben von:")} ${people.join(", ")}`
    : "";

  return {
    heading: t("💡 Suggestion from your approvals", "💡 Vorschlag aus deinen Freigaben"),
    evidence: `${what}: ${evidence}`,
    proposal,
    approvers,
  };
}

/** The bound the person typed, or why it is no number the server takes
 *  (positive, at most 28 integer digits). */
export function parseBound(text: string): number | "invalid" {
  const trimmed = text.trim();
  if (!/^\d+(\.\d+)?$/.test(trimmed)) return "invalid";
  const integer = trimmed.split(".")[0].replace(/^0+/, "");
  if (integer.length > 28) return "invalid";
  const n = Number(trimmed);
  return Number.isFinite(n) && n > 0 ? n : "invalid";
}
