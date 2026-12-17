// A seat carries two independent write toggles: agents and flows. Switching
// one must send the other's current value unchanged, so an admin granting
// "Manage flows" never strips "Manages agents" (or the other way round).
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const grantSeatMutate = vi.fn();

vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@tanstack/react-router")>();
  return {
    ...actual,
    Link: ({ children, className }: { children?: ReactNode; className?: string }) => (
      <a className={className}>{children}</a>
    ),
    useNavigate: () => vi.fn(),
  };
});

vi.mock("@/lib/roles-hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/roles-hooks")>();
  return {
    ...actual,
    useRoles: () => ({ data: [] }),
    useCreateMember: () => ({ mutate: vi.fn(), isPending: false }),
    useRenameMemberSubject: () => ({ mutate: vi.fn(), isPending: false }),
    useSetMemberPassword: () => ({ mutate: vi.fn(), isPending: false }),
    useAssignRole: () => ({ mutate: vi.fn(), isPending: false }),
    useGrantSeat: () => ({ mutate: grantSeatMutate, isPending: false }),
    useRevokeSeat: () => ({ mutate: vi.fn(), isPending: false }),
    useMintMemberPasswordReset: () => ({ mutate: vi.fn(), isPending: false }),
    useDeleteMember: () => ({ mutate: vi.fn(), isPending: false }),
    useResetMemberTwoFactor: () => ({ mutate: vi.fn(), isPending: false }),
  };
});

vi.mock("@/lib/hooks", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/hooks")>();
  return {
    ...actual,
    useAuthConfig: () => ({ data: { mode: "community" } }),
    useDepartments: () => ({
      data: {
        items: [
          { id: "d-sales", name: "Vertrieb" },
          { id: "d-buy", name: "Einkauf" },
        ],
      },
    }),
    useAuth: () => ({ data: { subject: "admin@example.com", memberId: "m-admin" } }),
  };
});

import { MemberDetailForm } from "@/routes/members.$memberId";

const MEMBER = {
  id: "m-1",
  subject: "anna@example.com",
  displayName: "Anna",
  seats: [
    {
      departmentId: "d-sales",
      departmentName: "Vertrieb",
      seatRole: "dept_viewer",
      agentManage: true,
      flowManage: false,
    },
  ],
};

function renderForm() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemberDetailForm member={MEMBER} />
    </QueryClientProvider>,
  );
}

describe("Member detail: the flow seat toggle", () => {
  beforeEach(() => grantSeatMutate.mockReset());

  it("shows Manage flows beside the agent toggle, reflecting the seat", () => {
    renderForm();
    expect(screen.getByRole("columnheader", { name: "Manage flows" })).toBeInTheDocument();
    const flows = screen.getByRole("switch", { name: "Manage flows: Vertrieb" });
    expect(flows).toHaveAttribute("aria-checked", "false");
    const agents = screen.getByRole("switch", { name: "Manages agents: Vertrieb" });
    expect(agents).toHaveAttribute("aria-checked", "true");
  });

  it("switching flows on keeps the agent toggle as it is", () => {
    renderForm();
    fireEvent.click(screen.getByRole("switch", { name: "Manage flows: Vertrieb" }));
    expect(grantSeatMutate).toHaveBeenCalledWith(
      {
        memberId: "m-1",
        departmentId: "d-sales",
        seatRole: "dept_viewer",
        agentManage: true,
        flowManage: true,
      },
      expect.anything(),
    );
  });

  it("switching agents off keeps the flow toggle as it is", () => {
    renderForm();
    fireEvent.click(screen.getByRole("switch", { name: "Manages agents: Vertrieb" }));
    expect(grantSeatMutate).toHaveBeenCalledWith(
      expect.objectContaining({ agentManage: false, flowManage: false }),
      expect.anything(),
    );
  });

  it("a new seat can be added with flow management on", () => {
    renderForm();
    fireEvent.click(screen.getByRole("switch", { name: "Manage flows" }));
    expect(screen.getByRole("switch", { name: "Manage flows" })).toHaveAttribute(
      "aria-checked",
      "true",
    );
  });
});
