import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { AgentDetail } from "@/lib/hooks-agent-detail";

const mutate = vi.fn();
vi.mock("@/lib/hooks-agent-detail", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/hooks-agent-detail")>();
  return { ...actual, useSetTemplateSharing: () => ({ mutate, isPending: false }) };
});

import { AgentTemplateSharingPanel } from "@/components/agent-template-sharing-panel";

function agent(over: Partial<AgentDetail> = {}): AgentDetail {
  return { id: "a1", name: "Nora", ...over } as AgentDetail;
}

const LABEL = "Share as an agent template with the organisation";

describe("AgentTemplateSharingPanel", () => {
  beforeEach(() => mutate.mockReset());

  it("renders the label and the help text", () => {
    render(<AgentTemplateSharingPanel agent={agent()} mayManage />);
    expect(screen.getByRole("switch", { name: LABEL })).not.toBeChecked();
    expect(screen.getByText(/see its instructions and its persona/)).toBeInTheDocument();
  });

  it("switches sharing on and off", () => {
    const { rerender } = render(<AgentTemplateSharingPanel agent={agent()} mayManage />);
    fireEvent.click(screen.getByRole("switch", { name: LABEL }));
    expect(mutate).toHaveBeenCalledWith({ enabled: true }, expect.anything());
    rerender(<AgentTemplateSharingPanel agent={agent({ sharedAsTemplate: true })} mayManage />);
    expect(screen.getByRole("switch", { name: LABEL })).toBeChecked();
    fireEvent.click(screen.getByRole("switch", { name: LABEL }));
    expect(mutate).toHaveBeenLastCalledWith({ enabled: false }, expect.anything());
  });

  it("is hidden for the tenant Assistant", () => {
    render(<AgentTemplateSharingPanel agent={agent()} mayManage isTenantAssistant />);
    expect(screen.queryByRole("switch")).toBeNull();
  });

  it("is disabled without write access", () => {
    render(<AgentTemplateSharingPanel agent={agent()} mayManage={false} />);
    expect(screen.getByRole("switch", { name: LABEL })).toBeDisabled();
  });
});
