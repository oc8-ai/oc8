import { render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const { granted, getMock } = vi.hoisted(() => ({
  granted: { current: new Set<string>() },
  getMock: vi.fn(),
}));

vi.mock("@/lib/governance-hooks", () => ({
  useMay: () => (p: string) => granted.current.has(p),
}));
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, api: { get: getMock, post: vi.fn() } };
});
vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@tanstack/react-router")>();
  return {
    ...actual,
    Link: ({
      children,
      to,
      params,
    }: {
      children: ReactNode;
      to: string;
      params?: { id: string };
    }) => <a href={params ? to.replace("$id", params.id) : to}>{children}</a>,
  };
});

import { ApiError } from "@/lib/api";
import { PersonalAssistantsPanel } from "@/components/personal-assistants-panel";
import { hireErrorText } from "@/lib/personal-hire";

const DEPT = { id: "d1", name: "Ada's assistants", kind: "personal" };

let mine: { enabled: boolean; department: unknown };
let agents: unknown[];

beforeEach(() => {
  granted.current = new Set(["department:own"]);
  mine = { enabled: true, department: null };
  agents = [];
  getMock.mockReset();
  getMock.mockImplementation((path: string) => {
    if (path === "/personal-department") return Promise.resolve(mine);
    if (path.startsWith("/agents")) return Promise.resolve({ items: agents, totalCount: 1 });
    return Promise.resolve([]);
  });
});

function renderPanel() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <PersonalAssistantsPanel />
    </QueryClientProvider>,
  );
}

describe("PersonalAssistantsPanel", () => {
  it("lists my personal agents linking to their pages", async () => {
    mine = { enabled: true, department: DEPT };
    agents = [{ id: "a1", name: "Pia" }];
    renderPanel();
    const link = (await screen.findByText("Pia")).closest("a");
    expect(link).toHaveAttribute("href", "/agents/a1");
    expect(getMock).toHaveBeenCalledWith(expect.stringContaining("departmentId=d1"));
  });

  it("sends the member to their personal department to hire, like any agent", async () => {
    mine = { enabled: true, department: DEPT };
    renderPanel();
    const link = (await screen.findByText(/open my personal department/i)).closest("a");
    expect(link).toHaveAttribute("href", "/departments/d1");
    expect(screen.queryByRole("button", { name: /hire/i })).toBeNull();
  });

  it("points to the departments list before the department exists", async () => {
    renderPanel();
    const link = (await screen.findByText(/open my personal department/i)).closest("a");
    expect(link).toHaveAttribute("href", "/departments");
  });

  it("says personal departments are off", async () => {
    mine = { enabled: false, department: DEPT };
    agents = [{ id: "a1", name: "Pia" }];
    renderPanel();
    expect(await screen.findByText("Pia")).toBeInTheDocument();
    expect(screen.getByText(/new hires are (turned )?off/i)).toBeInTheDocument();
    expect(screen.queryByText(/open my personal department/i)).toBeNull();
  });

  it("renders nothing without department:own", async () => {
    granted.current = new Set();
    const { container } = renderPanel();
    await waitFor(() => {
      expect(container).toBeEmptyDOMElement();
      expect(getMock).not.toHaveBeenCalled();
    });
  });
});

describe("hireErrorText", () => {
  const t = (en: string) => en;
  it.each([
    [409, { error: "personal_agent_limit" }, /maximum number of personal assistants/i],
    [403, { error: "personal_departments_disabled" }, /turned off/i],
    [404, "plugin not enabled", /not available/i],
    [422, { error: "template_not_personal" }, /not available/i],
    [422, { error: "login_not_usable" }, /can't be used/i],
    [409, { error: "hire_changed" }, /changed/i],
    [422, { code: "credential_incomplete", missing: ["host"] }, /missing details/i],
    [400, "tools outside the frame", /organisation's rules/i],
    [500, "boom", /couldn't hire/i],
  ])("maps a %s hire error to a readable reason", (status, detail, text) => {
    const err = new ApiError(typeof detail === "string" ? detail : JSON.stringify(detail), status, {
      detail,
    });
    expect(hireErrorText(err, t)).toMatch(text);
  });
});
