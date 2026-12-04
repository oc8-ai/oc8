import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { Skill } from "@/lib/skills";

// A capa skill marked auto_assign reaches an agent without an assignment. The
// Skills tab shows it with the capa it comes through and no remove button;
// the switch-off is an agent-scope assignment with enabled=false, and
// switching it on again deletes that assignment.

const useSkillsMock = vi.fn();
const useAgentSkillsMock = vi.fn();
const assignMutate = vi.fn();
const unassignMutate = vi.fn();

vi.mock("@/lib/hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/hooks")>();
  return {
    ...actual,
    useSkills: (...args: unknown[]) => useSkillsMock(...args),
    useAgentSkills: (...args: unknown[]) => useAgentSkillsMock(...args),
    useAssignSkill: () => ({ mutate: assignMutate, isPending: false }),
    useUnassignSkill: () => ({ mutate: unassignMutate, isPending: false }),
  };
});

import { AgentSkillsTab } from "@/routes/agents.$id";

const WORD: Skill = {
  id: "sk-word",
  name: "Word documents",
  description: "Create and edit Word files.",
  category: "documents",
  origin: "store",
  version: "1.4.0",
  author: "microsoft365",
  tools: ["microsoft365"],
  guardrails: [],
  instructions: "",
  currentVersionId: "v-word",
  usedByAgents: 0,
  updatedAt: "2026-12-03",
};

const AUTO = {
  id: null,
  agentId: "agent-1",
  skillId: "sk-word",
  skillName: "Word documents",
  skillVersionId: "v-word",
  semver: "1.4.0",
  enabled: true,
  auto: true,
  capa: "Microsoft 365",
};

function renderTab() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <AgentSkillsTab agentId="agent-1" agentName="Nora" mayManage={true} />
    </QueryClientProvider>,
  );
}

describe("AgentSkillsTab, automatic skills", () => {
  beforeEach(() => {
    useSkillsMock.mockReset();
    useAgentSkillsMock.mockReset();
    assignMutate.mockReset();
    unassignMutate.mockReset();
    useSkillsMock.mockReturnValue({ data: { items: [WORD] } });
  });

  it("shows the badge with the capa and no remove button", () => {
    useAgentSkillsMock.mockReturnValue({ data: [AUTO] });

    renderTab();

    expect(screen.getByText("Word documents")).toBeInTheDocument();
    expect(screen.getByText("Automatic via Microsoft 365")).toBeInTheDocument();
    expect(screen.queryByLabelText("Remove")).not.toBeInTheDocument();
  });

  it("turning it off creates an agent assignment with enabled=false", () => {
    useAgentSkillsMock.mockReturnValue({ data: [AUTO] });

    renderTab();
    screen.getByRole("button", { name: "Turn off for this agent" }).click();

    expect(assignMutate).toHaveBeenCalledWith(
      { agentId: "agent-1", skillVersionId: "v-word", enabled: false },
      expect.anything(),
    );
    expect(unassignMutate).not.toHaveBeenCalled();
  });

  it("turning it on again deletes the switch-off assignment", () => {
    useAgentSkillsMock.mockReturnValue({
      data: [{ ...AUTO, id: "assignment-off", enabled: false }],
    });

    renderTab();
    expect(screen.getByText("Off for this agent")).toBeInTheDocument();
    screen.getByRole("button", { name: "Turn on for this agent" }).click();

    expect(unassignMutate).toHaveBeenCalledWith(
      { agentId: "agent-1", assignmentId: "assignment-off" },
      expect.anything(),
    );
    expect(assignMutate).not.toHaveBeenCalled();
  });
});
