// The member's own personal department is listed among the departments,
// like any other, for its owner alone -- and opened (created from the
// organisation's defaults) the first time they come to the list.
import { render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { Department } from "@/lib/mock-data";

const m = vi.hoisted(() => ({
  mine: undefined as { enabled: boolean; department: unknown } | undefined,
  may: true,
  open: vi.fn(),
}));

vi.mock("@/lib/hooks", () => ({
  useDepartments: () => ({ data: { items: [], totalCount: 0 } }),
  useAgents: () => ({ data: { items: [], totalCount: 0 } }),
  useCreateDepartment: () => ({ mutate: vi.fn(), isPending: false }),
  useRestoreDepartment: () => ({ mutate: vi.fn(), isPending: false }),
  useMyPersonalDepartment: () => ({ data: m.mine }),
  useOpenMyPersonalDepartment: () => ({ mutate: m.open, isPending: false }),
}));

vi.mock("@/lib/hooks-copilot", () => ({
  useCopilotProfile: () => ({ data: undefined }),
}));

vi.mock("@/lib/governance-hooks", () => ({ useMay: () => () => m.may }));

vi.mock("@tanstack/react-router", () => ({
  createFileRoute: () => () => ({}),
  Link: ({
    children,
    to,
    params,
  }: {
    children: ReactNode;
    to: string;
    params?: { id: string };
  }) => <a href={to.replace("$id", params?.id ?? "")}>{children}</a>,
}));

import { DepartmentsPage } from "@/routes/departments.index";

const personal = {
  id: "p1",
  name: "Ada Lovelace",
  goal: "",
  okr: "",
  kind: "personal",
  icon: "user",
  accent: "#888",
  activity: 0,
  kpiValue: "0",
  kpiLabel: "tasks",
} as unknown as Department;

beforeEach(() => {
  m.mine = undefined;
  m.may = true;
  m.open.mockReset();
});

describe("the member's personal department on the departments list", () => {
  it("is listed as a department card, linking to it, marked personal", () => {
    m.mine = { enabled: true, department: personal };
    render(<DepartmentsPage />);
    expect(screen.getByText("Ada Lovelace")).toBeInTheDocument();
    // Oscar first, then the department.
    expect(screen.getAllByText("Personal")).toHaveLength(2);
    expect(screen.getAllByRole("link").map((a) => a.getAttribute("href"))).toEqual([
      "/oscar/settings",
      "/departments/p1",
    ]);
    expect(m.open).not.toHaveBeenCalled();
  });

  it("is opened the first time when the member has none yet", () => {
    m.mine = { enabled: true, department: null };
    render(<DepartmentsPage />);
    expect(m.open).toHaveBeenCalledTimes(1);
  });

  it("is not opened while the organisation has personal departments off", () => {
    m.mine = { enabled: false, department: null };
    render(<DepartmentsPage />);
    expect(m.open).not.toHaveBeenCalled();
    // Oscar needs none, so the area is not empty.
    expect(screen.getByRole("link")).toHaveAttribute("href", "/oscar/settings");
    expect(screen.queryByText(/no departments match/i)).toBeNull();
  });

  it("is not shown to someone who may not own one", () => {
    m.may = false;
    render(<DepartmentsPage />);
    expect(screen.queryByText("Personal")).toBeNull();
    expect(m.open).not.toHaveBeenCalled();
  });
});
