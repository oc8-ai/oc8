// Why a held call waits for a person, in words: `ApprovalDTO.reasonContext`
// (the decision's `reason_code` and context, `authz/pdp.py` and
// `oc8.guardrails.runtime`). Shared by the inbox pane and the held-call card.
import type { Approval } from "@/lib/hooks";

// Raw operator symbols (`ConditionOperator` in `authz/pdp.py`) shown as
// readable comparison signs rather than the wire tokens.
const OPERATOR_SYMBOLS: Record<string, string> = {
  ">": ">",
  ">=": "≥",
  "<": "<",
  "<=": "≤",
  "==": "=",
  "!=": "≠",
  in: "in",
  not_in: "not in",
};

// A wire name as words: `amount_total` -> "Amount Total".
function humanizeAttribute(name: string): string {
  return name
    .split("_")
    .map((word) =>
      word.length <= 2 ? word.toUpperCase() : word.charAt(0).toUpperCase() + word.slice(1),
    )
    .join(" ");
}

function formatReasonValue(value: unknown): string {
  if (typeof value === "number") return value.toLocaleString();
  if (value == null) return "?";
  return String(value);
}

/** Turns `ApprovalDTO.reasonContext` (Decision.reason_code/context, see
 *  `authz/pdp.py`) into a translated sentence. `null` for anything not raised
 *  via `authorize_tool_call` or a `reason_code` this pane doesn't know yet --
 *  the caller falls back to the raw `detail` string in that case. */
export function formatReasonContext(
  reasonContext: Approval["reasonContext"],
  t: (en: string, de: string) => string,
): string | null {
  if (!reasonContext || typeof reasonContext.code !== "string") return null;
  switch (reasonContext.code) {
    case "condition_matched": {
      const attribute = humanizeAttribute(String(reasonContext.attribute ?? ""));
      const operator = OPERATOR_SYMBOLS[String(reasonContext.operator ?? "")] ?? "?";
      const threshold = formatReasonValue(reasonContext.threshold);
      const actual = formatReasonValue(reasonContext.actual);
      return t(
        `A configured guardrail applies: ${attribute} ${operator} ${threshold} -- this one is ${actual}.`,
        `Es greift eine konfigurierte Guardrail: ${attribute} ${operator} ${threshold} -- dieser Wert liegt bei ${actual}.`,
      );
    }
    case "always_requires_approval": {
      const tool = reasonContext.tool ? humanizeAttribute(String(reasonContext.tool)) : "";
      return t(
        `This action${tool ? ` (${tool})` : ""} always requires approval, regardless of amount.`,
        `Diese Aktion${tool ? ` (${tool})` : ""} erfordert immer eine Freigabe, unabhängig vom Betrag.`,
      );
    }
    case "value_threshold_exceeded": {
      const threshold = formatReasonValue(reasonContext.threshold);
      const actual = formatReasonValue(reasonContext.actual);
      return t(
        `This exceeds the autonomous limit of ${threshold} -- this one is ${actual}.`,
        `Dies überschreitet das eigenständige Limit von ${threshold} -- dieser Wert liegt bei ${actual}.`,
      );
    }
    // An agent's own guardrail rule (`oc8.guardrails.runtime`). The rule's
    // id rides along in `guardrail.rule_id` for the audit, never for people.
    case "guardrail_approval":
    case "guardrail_condition": {
      const source = (reasonContext.guardrail as { source?: unknown } | undefined)?.source;
      if (source === "basic") {
        return t(
          "The agent's basic setting asks for approval for this kind of action.",
          "Die Grundeinstellung des Agenten verlangt für diese Art von Aktion eine Freigabe.",
        );
      }
      if (source === "risk_floor") {
        return t(
          "Deleting or irreversible actions always need approval.",
          "Löschende oder unumkehrbare Aktionen brauchen immer eine Freigabe.",
        );
      }
      return t(
        "The agent's guardrails require approval for this action.",
        "Die Guardrails des Agenten verlangen für diese Aktion eine Freigabe.",
      );
    }
    case "guardrail_strict":
      return t(
        "A guardrail for this action has not been checked yet, so it needs approval.",
        "Eine Guardrail für diese Aktion ist noch nicht geprüft – deshalb ist eine Freigabe nötig.",
      );
    case "guardrail_doubt":
      return t(
        "A guardrail could not be checked for this call (a value is missing or unclear), so it needs approval.",
        "Eine Guardrail ließ sich für diesen Aufruf nicht prüfen (ein Wert fehlt oder ist unklar) – deshalb ist eine Freigabe nötig.",
      );
    case "guardrail_never":
      return t(
        "The agent's guardrails never allow this action.",
        "Die Guardrails des Agenten erlauben diese Aktion nie.",
      );
    default:
      return null;
  }
}
