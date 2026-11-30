import type { GuardrailValue } from "@/components/guardrail-preset-picker";
import type { McpConnection } from "@/lib/hooks";

/** The guardrail a tool gets when added without choosing one: the capa's
 *  first usable library entry, else its recommended preset. */
export function preferredPreset(connection: McpConnection): GuardrailValue | null {
  if (connection.guardrailLibrary && connection.guardrailLibrary.length > 0) {
    const entry =
      connection.guardrailLibrary.find((e) => e.read || e.modify) ?? connection.guardrailLibrary[0];
    return {
      read: entry.read,
      modify: entry.modify,
      approvalActions: entry.approvalActions,
      approvalEur: entry.approvalEur,
      only: entry.only,
      conditions: [],
      limits: entry.limits ?? [],
    };
  }
  const recommended =
    connection.guardrailPresets.find((p) => p.recommended) ?? connection.guardrailPresets[0];
  if (!recommended) return null;
  return {
    read: recommended.read,
    modify: recommended.modify,
    approvalActions: recommended.approvalActions,
    approvalEur: recommended.approvalEur,
    only: recommended.only,
    conditions: [],
    limits: recommended.limits ?? [],
  };
}
