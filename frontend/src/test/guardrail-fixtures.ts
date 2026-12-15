// Shared catalog and rules for the "Was darf er?" component tests.
import type {
  ConnectionActions,
  FieldOption,
  GuardrailRule,
  GuardrailSet,
} from "@/lib/guardrail-rules";
import type { RuleSuggestion } from "@/lib/guardrails-api";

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

/** The email capa with a calendar and contacts, and what it proposes for
 *  "Selbstständig" (`selbststaendig_suggestions`: free/busy only). The
 *  suggestion also names a tool this catalog does not list. */
export const MAIL_WITH_CALENDAR: ConnectionActions = {
  ...MAIL,
  actions: [
    ...MAIL.actions,
    ...["calendar_check_free_busy", "calendar_get_event", "contacts_get"].map((tool) => ({
      tool,
      label: tool,
      kind: "read" as const,
      tier: "read" as const,
      right: "read",
      fields: [],
    })),
  ],
  selbststaendigSuggestions: [
    {
      key: "free_busy_only",
      state: "never",
      tools: ["calendar_get_event", "calendar_list_events", "contacts_get"],
      reasonEn: "So it never tells strangers about appointments or contacts",
      reasonDe: "Damit er Fremden keine Termin- oder Kontaktdaten verrät",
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

/** An open "up to" suggestion, as an approval card carries it (editors only). */
export const UP_TO_SUGGESTION: RuleSuggestion = {
  id: "s-1",
  agentId: "ag-1",
  connection: "odoo",
  connectionLabel: "Odoo",
  tool: "invoice_send",
  toolLabel: "Rechnung versenden",
  ownAction: null,
  ownActionLabel: null,
  tier: "write",
  pattern: "up_to",
  change: "new_rule",
  bound: 1900,
  oldBound: null,
  valueKind: "eur",
  fieldLabel: "Betrag",
  approved: 4,
  rejected: 1,
  highestApproved: 1940,
  lowestRejected: 8500,
  approvers: [
    { name: "Anna", you: false, count: 3 },
    { name: null, you: true, count: 1 },
  ],
  others: 0,
  domains: [],
  acceptedDomains: [],
  domainCounts: [],
  irreversibleSend: false,
  state: "open",
  ruleId: null,
  published: null,
  createdAt: "2026-12-12T09:00:00Z",
};

/** An open "domains" suggestion on an outward mail tool: two proposed
 *  recipient domains, never an address. */
export const DOMAINS_SUGGESTION: RuleSuggestion = {
  ...UP_TO_SUGGESTION,
  id: "s-d",
  connection: "mail",
  connectionLabel: "Mail",
  tool: "mail_send",
  toolLabel: "E-Mail senden",
  tier: "outward",
  pattern: "domains",
  bound: null,
  valueKind: "number",
  fieldLabel: null,
  approved: 12,
  rejected: 0,
  highestApproved: null,
  lowestRejected: null,
  domains: ["kunde.de", "partner.de"],
  domainCounts: [
    { domain: "kunde.de", approved: 5 },
    { domain: "partner.de", approved: 7 },
  ],
};
