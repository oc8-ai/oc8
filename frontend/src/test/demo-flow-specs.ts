// The flows the demo seed publishes (backend seed/demo_showcase.py), with
// fixed department ids: what a flow editor must load and publish back intact.

const VERTRIEB = "6f1c3a52-0b8e-4c1d-9a51-1f0e7d2c4b10";
const ENTWICKLUNG = "8a2d4b63-1c9f-4d2e-8b62-2a1f8e3d5c21";
const BUCHHALTUNG = "9b3e5c74-2d0a-4e3f-9c73-3b2a9f4e6d32";

export const QUOTE_TO_CASH_SPEC = {
  id: "quote-to-cash",
  version: "1.0.0",
  trigger: { event: "sales.deal.won", from_department_id: VERTRIEB },
  stages: [
    {
      id: "kickoff",
      handoff: {
        type: "project.kickoff",
        to_department_id: ENTWICKLUNG,
        gate: "approval",
        payload_map: {
          customer: "$.customer",
          scope: "$.scope",
          budget_eur: "$.budget_eur",
          deadline: "$.deadline",
        },
      },
    },
    {
      id: "build",
      after: "kickoff.completed",
      handoff: {
        type: "dev.project.start",
        to_department_id: ENTWICKLUNG,
        payload_map: {
          customer: "$.customer",
          milestone: "$.milestone",
          budget_eur: "$.budget_eur",
        },
      },
    },
    {
      id: "invoice",
      after: "build.completed",
      handoff: {
        type: "finance.invoice.create",
        to_department_id: BUCHHALTUNG,
        payload_map: {
          customer: "$.customer",
          amount_eur: "$.budget_eur",
          project_ref: "$.project_ref",
        },
      },
    },
  ],
};

export const CUSTOMER_ONBOARDING_SPEC = {
  id: "customer-onboarding",
  version: "1.0.0",
  trigger: { event: "sales.deal.won", from_department_id: VERTRIEB },
  stages: [
    {
      id: "welcome",
      handoff: {
        type: "customer.welcome",
        to_department_id: VERTRIEB,
        payload_map: { customer: "$.customer", plan: "$.plan" },
      },
    },
  ],
};
