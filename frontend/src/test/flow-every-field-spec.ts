// A flow spec with every kind and every field the canvas editor models, in
// the form it publishes: what loading and republishing must keep as it is.

export const DEPT_SALES = "11111111-1111-4111-8111-111111111111";
export const DEPT_OPS = "22222222-2222-4222-8222-222222222222";
export const AGENT_A = "33333333-3333-4333-8333-333333333333";
export const AGENT_B = "44444444-4444-4444-8444-444444444444";

/** Every kind and every field the editor models, in the form it publishes. */
export const EVERY_FIELD: Record<string, unknown> = {
  id: "quote",
  version: "1.4.2",
  trigger: { event: "work.requested", from_department_id: DEPT_SALES },
  stages: [
    {
      id: "intake",
      kind: "handoff",
      handoff: {
        type: "project.kickoff",
        to_department_id: DEPT_OPS,
        gate: "approval",
        payload_map: { customer: "$.customer", budget_eur: "$.budget_eur" },
      },
    },
    {
      id: "assess",
      kind: "agent",
      after: "intake.completed",
      condition: "$.budget_eur > 1000",
      agent: {
        agent_id: AGENT_A,
        instruction: "List the lines of {{customer}}",
        result_fields: [
          {
            name: "positions",
            description: "The lines",
            type: "list",
            item_fields: [
              { name: "article", description: "", type: "string" },
              { name: "qty", description: "How many", type: "number" },
            ],
          },
          { name: "risk", description: "", type: "choice", options: ["low", "high"] },
          { name: "urgent", description: "", type: "boolean" },
        ],
        retries: 2,
        timeout_minutes: 30,
      },
    },
    {
      id: "price",
      kind: "for_each",
      after: ["assess.completed", "assess.failed"],
      for_each: {
        agent_id: AGENT_B,
        items: "stages.assess.result.positions",
        instruction: "Price {{item.article}} x {{item.qty}}",
        result_fields: [{ name: "price", description: "", type: "number" }],
        retries: 1,
        timeout_minutes: 10,
        max_tokens_per_item: 50000,
      },
    },
    {
      id: "lines",
      kind: "for_each",
      after_all: ["intake.completed"],
      for_each: {
        agent_id: AGENT_B,
        items: "lines",
        instruction: "Check {{item}}",
        result_fields: [{ name: "ok", description: "", type: "boolean" }],
      },
    },
    {
      id: "approve",
      kind: "approval",
      after_all: ["price.completed", "lines.completed"],
      condition: "$.stages.price.result.failed == 0",
      approval: {
        department_id: DEPT_OPS,
        title: "Approve the quote",
        detail: "Total {{stages.assess.result.risk}}",
        expires_after_hours: 24,
      },
      repeat: { back_to: "assess", when: "rejected", max: 2 },
    },
  ],
};
