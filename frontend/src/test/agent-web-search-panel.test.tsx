import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { AgentDetail } from "@/lib/hooks-agent-detail";

// An agent's own "Web search" switch (definition.web_search): on for an
// agent that never had it set, and of no use while the organisation has no
// search provider.

const mutate = vi.fn();
const search = vi.hoisted(() => ({ available: true, isLoading: false, isError: false }));
vi.mock("@/lib/hooks-agent-detail", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/hooks-agent-detail")>();
  return { ...actual, useSetAgentWebSearch: () => ({ mutate, isPending: false }) };
});
vi.mock("@/lib/web-search", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/web-search")>()),
  useWebSearchAvailability: () => search,
}));

import { AgentWebSearchPanel } from "@/components/agent-web-search-panel";

function agent(over: Partial<AgentDetail> = {}): AgentDetail {
  return { id: "a1", name: "Nora", ...over } as AgentDetail;
}

describe("AgentWebSearchPanel", () => {
  beforeEach(() => {
    mutate.mockReset();
    Object.assign(search, { available: true, isLoading: false, isError: false });
  });

  it("is on for an agent that never had it set, and says where searches go", () => {
    render(<AgentWebSearchPanel agent={agent()} mayManage />);
    const toggle = screen.getByRole("switch", { name: "Web search" });
    expect(toggle).toBeChecked();
    expect(toggle).toBeEnabled();
    expect(
      screen.getByText(/Searches go to the organisation's search provider/),
    ).toBeInTheDocument();
    expect(screen.getByText(/never used once a run holds restricted content/)).toBeInTheDocument();
  });

  it("switches it off and on", () => {
    const { rerender } = render(<AgentWebSearchPanel agent={agent()} mayManage />);
    fireEvent.click(screen.getByRole("switch", { name: "Web search" }));
    expect(mutate).toHaveBeenCalledWith({ enabled: false }, expect.anything());

    rerender(<AgentWebSearchPanel agent={agent({ webSearch: false })} mayManage />);
    const toggle = screen.getByRole("switch", { name: "Web search" });
    expect(toggle).not.toBeChecked();
    fireEvent.click(toggle);
    expect(mutate).toHaveBeenLastCalledWith({ enabled: true }, expect.anything());
  });

  it("is read-only for someone who may not manage the agent", () => {
    render(<AgentWebSearchPanel agent={agent()} mayManage={false} />);
    expect(screen.getByRole("switch", { name: "Web search" })).toBeDisabled();
  });

  it("is disabled with a hint while the organisation has no web search", () => {
    search.available = false;
    render(<AgentWebSearchPanel agent={agent()} mayManage />);
    const toggle = screen.getByRole("switch", { name: "Web search" });
    expect(toggle).toBeDisabled();
    // Shown as what happens: no run searches, whatever the agent's setting.
    expect(toggle).not.toBeChecked();
    expect(screen.getByText(/Your organisation has no web search set up/)).toBeInTheDocument();
    fireEvent.click(toggle);
    expect(mutate).not.toHaveBeenCalled();
  });

  it("does not claim there is no web search while it is still asking", () => {
    Object.assign(search, { available: false, isLoading: true });
    render(<AgentWebSearchPanel agent={agent()} mayManage />);
    const toggle = screen.getByRole("switch", { name: "Web search" });
    // Not changeable yet, but shown as the agent's own setting, without the hint.
    expect(toggle).toBeDisabled();
    expect(toggle).toBeChecked();
    expect(screen.queryByText(/has no web search set up/)).toBeNull();
  });

  it("keeps the switch usable when the organisation's setting could not be read", () => {
    Object.assign(search, { available: false, isError: true });
    render(<AgentWebSearchPanel agent={agent()} mayManage />);
    const toggle = screen.getByRole("switch", { name: "Web search" });
    expect(toggle).toBeEnabled();
    expect(toggle).toBeChecked();
    expect(screen.queryByText(/has no web search set up/)).toBeNull();
    expect(screen.getByText(/Couldn't check whether your organisation/)).toBeInTheDocument();
    fireEvent.click(toggle);
    expect(mutate).toHaveBeenCalledWith({ enabled: false }, expect.anything());
  });
});
