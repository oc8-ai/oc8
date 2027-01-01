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

type Translate = (en: string, de: string) => string;

/** What one call does beyond its name (`CallEffects` in
 *  `agent/bulk_calls.py`): how many records it changes, their total value
 *  where known, and that it deletes linked records. `null` for an ordinary
 *  call. */
function formatEffects(raw: unknown, t: Translate): string | null {
  if (!raw || typeof raw !== "object") return null;
  const effects = raw as Record<string, unknown>;
  const said: string[] = [];
  if (typeof effects.records === "number") {
    const records = effects.records.toLocaleString();
    const one = effects.records === 1;
    const total = typeof effects.total === "number" ? effects.total.toLocaleString() : null;
    if (total === null) {
      said.push(
        one
          ? t("This one call changes 1 record.", "Dieser eine Aufruf ändert 1 Datensatz.")
          : t(
              `This one call changes ${records} records.`,
              `Dieser eine Aufruf ändert ${records} Datensätze.`,
            ),
      );
    } else {
      const worth = effects.partial ? t(`at least ${total}`, `mindestens ${total}`) : total;
      said.push(
        one
          ? t(
              `This one call changes 1 record with a total value of ${worth}.`,
              `Dieser eine Aufruf ändert 1 Datensatz mit einem Gesamtwert von ${worth}.`,
            )
          : t(
              `This one call changes ${records} records with a total value of ${worth}.`,
              `Dieser eine Aufruf ändert ${records} Datensätze mit einem Gesamtwert von ${worth}.`,
            ),
      );
    }
  }
  if (effects.deletes_linked) {
    const count = effects.deletes_count;
    const deleted = typeof count === "number" ? count.toLocaleString() : null;
    said.push(
      deleted === null
        ? t("It also deletes linked records.", "Dabei werden auch verknüpfte Datensätze gelöscht.")
        : count === 1
          ? t(
              "It also deletes 1 linked record.",
              "Dabei wird auch 1 verknüpfter Datensatz gelöscht.",
            )
          : t(
              `It also deletes ${deleted} linked records.`,
              `Dabei werden auch ${deleted} verknüpfte Datensätze gelöscht.`,
            ),
    );
  }
  return said.length > 0 ? said.join(" ") : null;
}

/** Turns `ApprovalDTO.reasonContext` (Decision.reason_code/context, see
 *  `authz/pdp.py`) into a translated sentence. `null` for anything not raised
 *  via `authorize_tool_call` or a `reason_code` this pane doesn't know yet --
 *  the caller falls back to the raw `detail` string in that case. A call that
 *  does more than its name says is told so after the reason. */
export function formatReasonContext(
  reasonContext: Approval["reasonContext"],
  t: Translate,
): string | null {
  const reason = formatReason(reasonContext, t);
  const effects = reason && formatEffects(reasonContext?.effects, t);
  return effects ? `${reason} ${effects}` : reason;
}

/** What a card says that the reader's own "Always allow" rule left to them, because the
 *  run makes the same call again and again; `null` for any other card. */
export function ruleLimitText(
  approval: Pick<Approval, "ruleLimitReached">,
  t: Translate,
): string | null {
  return approval.ruleLimitReached
    ? t(
        "Answered by your rule three times already, the call repeats.",
        "Deine Regel hat denselben Aufruf schon dreimal beantwortet, er wiederholt sich.",
      )
    : null;
}

function formatReason(reasonContext: Approval["reasonContext"], t: Translate): string | null {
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
      if (source === "shared_name") {
        return t(
          "Another system has the same name as the one the agent's guardrails allow this for, so it needs approval. Once one of them has another name, the rule applies again.",
          "Ein anderes System heißt genauso wie das, für das die Guardrails des Agenten dies erlauben – deshalb ist eine Freigabe nötig. Sobald eines der beiden anders heißt, gilt die Regel wieder.",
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
    // `b_direct_access.MESSENGER_WORDS`.
    case "messenger_words":
      return t(
        "Something written in a messenger went into this answer, so each use of this access needs an approval.",
        "In diese Antwort ist etwas eingeflossen, das in einem Messenger geschrieben wurde. Deshalb braucht jede Nutzung dieses Zugriffs eine Freigabe.",
      );
    default:
      return null;
  }
}
