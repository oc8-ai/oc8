import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const { get, granted } = vi.hoisted(() => ({
  get: vi.fn(),
  granted: { current: new Set<string>() },
}));
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, api: { get, post: vi.fn(), patch: vi.fn() } };
});
vi.mock("@/lib/governance-hooks", () => ({
  useMay: () => (p: string) => granted.current.has(p),
}));
vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@tanstack/react-router")>();
  return {
    ...actual,
    Link: ({ children, to, ...rest }: { children: ReactNode; to: string }) => (
      <a href={to} {...rest}>
        {children}
      </a>
    ),
  };
});

import { PersonalAssistantsPanel } from "@/components/personal-assistants-panel";
import { DepartmentsPage } from "@/routes/departments.index";

const PROFILE = { displayName: "Oscar", status: "ready", activeCount: 0, pausedAt: null };

function shown(ui: ReactNode, mine: { enabled: boolean; department: unknown }) {
  get.mockImplementation(async (path: string) => {
    if (path === "/copilot/profile") return PROFILE;
    if (path === "/personal-department") return mine;
    return { items: [], totalCount: 0 };
  });
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}
const tile = () => screen.findByRole("link", { name: /Oscar/ });

beforeEach(() => {
  get.mockReset();
  granted.current = new Set(["copilot:use", "department:own"]);
});

describe.each([
  ["the departments", () => <DepartmentsPage />],
  ["the profile", () => <PersonalAssistantsPanel />],
])("Oscar's tile on %s", (_where, page) => {
  it.each([
    ["with no personal department", { enabled: true, department: null }],
    ["when they are switched off", { enabled: false, department: null }],
  ])("is first, %s", async (_name, mine) => {
    shown(page(), mine);
    expect(await tile()).toHaveAttribute("href", "/oscar/settings");
    expect(screen.getAllByRole("link")[0]).toBe(await tile());
  });

  it("is there for who may own no department", async () => {
    granted.current = new Set(["copilot:use"]);
    shown(page(), { enabled: false, department: null });
    expect(await tile()).toBeInTheDocument();
    expect(get).not.toHaveBeenCalledWith("/personal-department");
  });

  it("offers neither to delete nor to archive him", async () => {
    shown(page(), { enabled: false, department: null });
    const card = await tile();
    expect(card.querySelector("button")).toBeNull();
    expect(card.textContent).not.toMatch(/delete|archive|remove/i);
  });

  it("is not there without the right to talk to him", async () => {
    granted.current = new Set(["department:own"]);
    shown(page(), { enabled: true, department: null });
    await waitFor(() => expect(get).toHaveBeenCalledWith("/personal-department"));
    expect(screen.queryByText("Oscar")).toBeNull();
    expect(get).not.toHaveBeenCalledWith("/copilot/profile");
  });
});
