// A paused agent runs no batch: the Batch tab says why and how to change it.
import { render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/agent-batches", async (orig) => ({
  ...(await orig<typeof import("@/lib/agent-batches")>()),
  useAgentBatches: () => ({
    isLoading: false,
    isError: false,
    data: { available: false, unavailableReason: "paused", mayStart: false, batches: [] },
  }),
}));

import { AgentBatchTab } from "@/components/agent-batch-tab";
import { LanguageProvider } from "@/lib/i18n";

beforeEach(() => window.localStorage.setItem("oc8-lang", "de"));
afterEach(() => window.localStorage.removeItem("oc8-lang"));

describe("Batch tab of a paused agent", () => {
  it("says the agent is paused", () => {
    render(
      <LanguageProvider>
        <AgentBatchTab agentId="a1" batchId={null} />
      </LanguageProvider>,
    );
    expect(
      screen.getByText("Der Agent ist pausiert. Setze ihn fort, um einen Batch zu starten."),
    ).toBeInTheDocument();
  });
});
