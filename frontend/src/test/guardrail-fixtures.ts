// Shared catalog and rules for the "Was darf er?" component tests.
import type {
  ConnectionActions,
  FieldOption,
  GuardrailRule,
  GuardrailSet,
} from "@/lib/guardrail-rules";

export const TO_FIELD: FieldOption = {
  ref: { source: "arg", path: "to" },
  label: "Empfänger",
  type: "text",
  ops: ["contains", "ends_with", "eq"],
};
export const SUBJECT_FIELD: FieldOption = {
  ref: { source: "arg", path: "subject" },
  label: "Betreff",
  type: "text",
  ops: ["contains", "ends_with", "eq"],
};
export const AMOUNT_FIELD: FieldOption = {
  ref: { source: "capa", key: "value_eur" },
  label: "Betrag (€)",
  type: "number",
  ops: ["between", "gt", "lt"],
};
export const PAID_FIELD: FieldOption = {
  ref: { source: "arg", path: "paid" },
  label: "Bezahlt",
  type: "boolean",
  ops: ["eq"],
};
export const DUE_FIELD: FieldOption = {
  ref: { source: "arg", path: "due" },
  label: "Fällig am",
  type: "date",
  ops: ["after", "before", "within_days"],
};

export const MAIL: ConnectionActions = {
  connection: "email",
  label: "E-Mail",
  schemaKnown: true,
  connectionFields: [],
  actions: [
    {
      tool: "mail_read",
      label: "Mail lesen",
      kind: "read",
      tier: "read",
      right: "read",
      fields: [],
    },
    {
      tool: "draft_save",
      label: "Entwurf speichern",
      kind: "write",
      tier: "write",
      right: "modify",
      fields: [],
    },
    {
      tool: "mail_send",
      label: "Mail senden",
      kind: "outward",
      tier: "outward",
      right: "modify",
      fields: [TO_FIELD, SUBJECT_FIELD],
    },
    {
      tool: "mail_delete",
      label: "Mail löschen",
      kind: "delete",
      tier: "destructive",
      right: "modify",
      fields: [],
    },
  ],
};

export const ODOO: ConnectionActions = {
  connection: "odoo",
  label: "Odoo",
  schemaKnown: true,
  connectionFields: [AMOUNT_FIELD],
  actions: [
    {
      tool: "invoice_send",
      label: "Rechnung senden",
      kind: "outward",
      tier: "outward",
      right: "modify",
      fields: [AMOUNT_FIELD, PAID_FIELD, DUE_FIELD],
    },
    {
      tool: "partner_read",
      label: "Kontakt lesen",
      kind: "read",
      tier: "read",
      right: "read",
      fields: [],
    },
  ],
};

export function rule(partial: Partial<GuardrailRule>): GuardrailRule {
  return {
    id: "r-1",
    scope: {},
    state: null,
    conditions: [],
    accepted: true,
    origin: "user",
    ...partial,
  };
}

export const EMPTY_SET: GuardrailSet = { basic: "ausgewogen", rules: [] };
