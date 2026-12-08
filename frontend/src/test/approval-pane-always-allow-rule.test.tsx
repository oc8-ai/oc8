import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

vi.mock("@/lib/governance-hooks", () => ({ useMay: () => () => true }));

import { ApprovalPane } from "@/components/dashboard/widgets/approvals-widget";
import type { Approval } from "@/lib/hooks";

const HELD: Approval = {
  id: "a1",
  agentId: "agent-1",
  agentName: "Nora",
  title: "Nora wants to call mail_draft",
  detail: "",
  amount: null,
  time: "",
  status: "pending",
  actionType: "tool_send",
  toolName: "mail_draft",
  toolArguments: { to: "x@kunde.de" },
};

function renderPane(approval: Approval, onDecide = vi.fn()) {
  render(
    <ApprovalPane
      approval={approval}
      mayAct
      viewOnlyBecause="seat"
      busy={false}
      onDecide={onDecide}
    />,
  );
  return onDecide;
}

describe('"Immer erlauben" as a rule on the agent', () => {
  it("offers it when the server says it adds a rule, and sends it with the approval", () => {
    const onDecide = renderPane({ ...HELD, alwaysAllowOffered: true, alwaysAllowAsRule: true });
    const toggle = screen.getByRole("button", { name: /always allow/i });
    expect(toggle).toHaveAttribute("title", expect.stringMatching(/rule to Nora/i));
    fireEvent.click(toggle);
    fireEvent.click(screen.getByRole("button", { name: /^approve$/i }));
    fireEvent.click(screen.getByRole("button", { name: /yes, approve/i }));
    expect(onDecide).toHaveBeenLastCalledWith(
      expect.objectContaining({ id: "a1" }),
      "approve",
      "",
      null,
      true,
    );
  });

  it("offers nothing when the server does not", () => {
    renderPane({ ...HELD, alwaysAllowOffered: false, alwaysAllowAsRule: false });
    expect(screen.queryByRole("button", { name: /always allow/i })).toBeNull();
  });
});
