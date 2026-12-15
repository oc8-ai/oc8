// A rule suggestion in words, for the banner under "Was darf er?" (and the
// approval card): what the approvals were, what the rule would do, who
// approved. The proposal mirrors the backend's
// `copilot/guardrail_words.suggestion_words`. Only `valueKind` "eur" is
// money ("1.940 €"); every other value is a plain number ("1.940"), as the
// rules' own test evidence (`formatTestEvidence`). A "domains" suggestion
// names recipient domains (`@`-prefixed) and their counts, never an
// address (D1).
import { euro, formatNumber } from "@/lib/guardrail-rules";
import type { RuleSuggestion } from "@/lib/guardrails-api";

type T = (en: string, de: string) => string;

export interface SuggestionText {
  heading: string;
  evidence: string;
  proposal: string;
  /** The approval card's one line on what was approved, everyone's
   *  approvals counted (so no "du"). Without its 💡: the card shows that
   *  apart, hidden from screen readers. */
  shortEvidence: string;
  /** Empty when nobody is counted. */
  approvers: string;
}

function value(n: number, s: RuleSuggestion, lang: "de" | "en"): string {
  return s.valueKind === "eur" ? euro(n, lang === "de") : formatNumber(n, lang);
}

function times(n: number): string {
  return `${n}×`;
}

/** `@a.de`, `@a.de und @b.de`, `@a.de, @b.de und @c.de` (the backend's
 *  `guardrail_words._joined`). */
function joined(domains: string[], t: T): string {
  const named = domains.map((d) => `@${d}`);
  if (named.length <= 1) return named.join("");
  return t("{a} and {b}", "{a} und {b}")
    .replace("{a}", named.slice(0, -1).join(", "))
    .replace("{b}", named[named.length - 1]);
}

/** The new domains' counts, most approved first: "7× an @partner.de". */
function domainCounts(s: RuleSuggestion, t: T): string[] {
  return [...s.domainCounts]
    .sort((a, b) => b.approved - a.approved || a.domain.localeCompare(b.domain))
    .map((c) =>
      t("{n} to {d}", "{n} an {d}")
        .replace("{n}", times(c.approved))
        .replace("{d}", `@${c.domain}`),
    );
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

  const domains = s.pattern === "domains";
  const counted = domains ? domainCounts(s, t) : [];
  const approved = counted.length ? counted.join(", ") : times(s.approved);
  let evidence = t("approved {n}", "{n} freigegeben").replace("{n}", approved);
  if (s.pattern === "up_to") {
    if (s.highestApproved !== null) {
      evidence += t(", all up to {v}", ", alle bis {v}").replace(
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
  } else if (domains) {
    evidence += t(" – rejected {n}", " – {n} abgelehnt").replace("{n}", times(s.rejected));
  }
  if (domains && s.acceptedDomains.length) {
    evidence += t(" (already on its own: {d})", " (schon selbstständig: {d})").replace(
      "{d}",
      joined(s.acceptedDomains, t),
    );
  }

  // The card names the most approved domain only.
  const shortApproved = counted.length ? counted[0] : times(s.approved);

  const shortEvidence =
    s.pattern === "up_to" && s.highestApproved !== null
      ? t("Often approved: {n} up to {v}", "Das wird oft freigegeben: {n} bis {v}")
          .replace("{n}", times(s.approved))
          .replace("{v}", value(s.highestApproved, s, lang))
      : s.rejected === 0
        ? t(
            "Often approved: {n}, never rejected",
            "Das wird oft freigegeben: {n}, nie abgelehnt",
          ).replace("{n}", shortApproved)
        : t("Often approved: {n}", "Das wird oft freigegeben: {n}").replace("{n}", shortApproved);

  let proposal: string;
  if (domains && s.domains.length) {
    proposal = t(
      "→ From now on on its own to {d}, to everyone else with approval?",
      "→ Künftig an {d} selbstständig, an alle anderen mit Freigabe?",
    ).replace("{d}", joined(s.domains, t));
  } else if (s.pattern !== "up_to" || s.bound === null) {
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
    shortEvidence,
    approvers,
  };
}

/** The bound the person typed as the exact decimal the server takes
 *  (`AcceptRuleSuggestionRequest.bound`: positive, at most 28 integer
 *  digits), canonical ("007" -> "7", "19.50" -> "19.5"); never through a
 *  float, so a long bound keeps every digit. */
export function parseBound(text: string): string | "invalid" {
  const trimmed = text.trim();
  if (!/^\d+(\.\d+)?$/.test(trimmed)) return "invalid";
  const [whole, fraction = ""] = trimmed.split(".");
  const integer = whole.replace(/^0+/, "") || "0";
  const decimals = fraction.replace(/0+$/, "");
  if (integer.length > 28) return "invalid";
  if (integer === "0" && decimals === "") return "invalid";
  return decimals ? `${integer}.${decimals}` : integer;
}

/** A suggested bound as the input's starting text: plain digits, never an
 *  exponent ("1e+27"). */
export function boundText(bound: number | null): string {
  if (bound === null) return "";
  return bound.toLocaleString("en-US", { useGrouping: false, maximumFractionDigits: 20 });
}
