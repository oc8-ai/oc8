// Task 18 (Design System Consistency plan): the Agents list page now goes
// through <ListToolbar> (Task 14) instead of the old hand-rolled search box
// -- server-side search/filter/group/page/archive state lives in a local
// `ListQueryState` and is threaded straight into `useAgents(params)` (Task
// 15). Mirrors Task 16's `skills-list-toolbar.test.tsx`.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// Only the archived-row-not-clickable test below needs actual `<a>` markup to
// assert against -- `<Link>` from @tanstack/react-router throws without a
// <RouterProvider> in the tree, which this lightweight render tree (like
// every other *-list-toolbar test) deliberately doesn't set up. Stubbing it
// as a plain anchor keeps the real component tree (including the desktop
// table's archived/non-archived branch) exercised without that dependency.
vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@tanstack/react-router")>();
  return {
    ...actual,
    Link: ({
      children,
      className,
    }: {
      children?: ReactNode;
      className?: string;
      to?: string;
      params?: unknown;
    }) => <a className={className}>{children}</a>,
  };
});

const useAgentsMock = vi.fn();
const personalMock: { data: unknown } = { data: undefined };

const lifecycleMutate = vi.fn();
const manage = { value: true };

vi.mock("@/lib/governance-hooks", () => ({
  useMay: () => () => true,
  useMayManageAgent: () => () => manage.value,
}));

vi.mock("@/lib/hooks", () => ({
  useKnownAssistant: () => ({ data: undefined }),
  useMyPersonalDepartment: () => personalMock,
  useOpenMyPersonalDepartment: () => ({ mutate: () => {}, mutateAsync: async () => ({}) }),
  usePersonalTemplates: () => ({ data: [] }),
  useAgentTemplates: () => ({ data: [] }),
  useHirePersonalTemplate: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useInstantiateAgentTemplate: () => ({ mutateAsync: vi.fn(), isPending: false, reset: () => {} }),
  useAgents: (params: unknown) => useAgentsMock(params),
  useDepartments: () => ({ data: { items: [], totalCount: 0 } }),
  useRestoreAgent: () => ({ mutate: vi.fn(), isPending: false }),
  useAgentLifecycle: () => ({ mutate: lifecycleMutate, isPending: false }),
  // Pulled in transitively by <NewAgentDialog>, rendered (but closed) on
  // every page load.
  useModels: () => ({ data: [] }),
  useModelProviders: () => ({ data: [] }),
  useMcpConnections: () => ({ data: [] }),
  useTriggerEvents: () => ({ data: [] }),
  useMcpLogins: () => ({ data: [] }),
  useCredentialTypes: () => ({ data: [] }),
  useCredentials: () => ({ data: [] }),
  useCreateMcpLogin: () => ({ mutateAsync: vi.fn() }),
  useDepartmentTools: () => ({ data: { tools: {} } }),
  useCreateAgent: () => ({ mutateAsync: vi.fn(), isPending: false, reset: () => {} }),
  useCreateAgentTrigger: () => ({ mutateAsync: vi.fn() }),
  useAuth: () => ({ data: undefined }),
}));

import { LanguageProvider } from "@/lib/i18n";
import { AgentsPage } from "@/routes/agents.index";

function renderPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <AgentsPage />
    </QueryClientProvider>,
  );
}

describe("Agents list page", () => {
  beforeEach(() => {
    useAgentsMock.mockReset();
    useAgentsMock.mockReturnValue({ data: { items: [], totalCount: 0 } });
  });

  it("re-fetches with the typed search term", async () => {
    renderPage();

    fireEvent.change(screen.getByPlaceholderText(/search agents/i), {
      target: { value: "vera" },
    });

    const lastCall = useAgentsMock.mock.calls.at(-1)?.[0];
    expect(lastCall).toMatchObject({ search: "vera" });
  });

  it("shows the archived toggle and re-fetches with includeArchived when checked", async () => {
    renderPage();

    fireEvent.click(screen.getByText(/show archived/i));

    const lastCall = useAgentsMock.mock.calls.at(-1)?.[0];
    expect(lastCall).toMatchObject({ includeArchived: true });
  });

  // Fix-round regression test (whole-branch review finding): the desktop
  // table used to wrap EVERY row in <Link to="/agents/$id">, including
  // archived ones -- but `visible_agent` (agents/repo.py) filters
  // `deleted_at IS NULL`, so an archived agent's detail route 404s. The
  // mobile-card branch already special-cased this correctly; the desktop
  // table now mirrors it.
  it("does not wrap an archived agent's desktop row in a Link, unlike an active agent's row", () => {
    useAgentsMock.mockReturnValue({
      data: {
        items: [
          {
            id: "agent-active",
            name: "Vera",
            role: "SDR",
            avatarColor: "#0af",
            status: "running",
            llm: "gpt-4",
            tools: [],
            lastRun: "2m ago",
            tasksToday: 3,
          },
          {
            id: "agent-archived",
            name: "Otto",
            role: "SDR",
            avatarColor: "#0af",
            status: "paused",
            llm: "gpt-4",
            tools: [],
            lastRun: "1d ago",
            tasksToday: 0,
            deletedAt: "2026-08-01T00:00:00Z",
          },
        ],
        totalCount: 2,
      },
    });

    renderPage();

    fireEvent.click(screen.getByText(/show archived/i));

    // Both the desktop table and the mobile card list render in JSDOM at
    // once (only CSS breakpoints hide one) -- scope to the table (the only
    // <table> on the page) so this doesn't also pick up the mobile card,
    // which already handled the archived case correctly before this fix.
    const table = screen.getByRole("table");
    const activeName = within(table).getByText("Vera");
    const archivedName = within(table).getByText("Otto");

    expect(activeName.closest("a")).not.toBeNull();
    expect(archivedName.closest("a")).toBeNull();
  });
});

describe("Agents list grouping", () => {
  const agent = (id: string, name: string, departmentId: string | null) => ({
    id,
    name,
    role: "SDR",
    avatarColor: "#0af",
    status: "running",
    llm: "gpt-4",
    tools: [],
    lastRun: "2m ago",
    tasksToday: 0,
    departmentId,
  });

  beforeEach(() => {
    useAgentsMock.mockReset();
    personalMock.data = undefined;
  });

  it("groups by department by default", () => {
    useAgentsMock.mockReturnValue({ data: { items: [], totalCount: 0 } });
    renderPage();
    expect(useAgentsMock.mock.calls.at(-1)?.[0]).toMatchObject({ groupBy: "departmentId" });
  });

  it("files a personal-department agent under 'Personal', not 'No department'", () => {
    personalMock.data = { enabled: true, department: { id: "dept-me", name: "Ada's assistants" } };
    useAgentsMock.mockReturnValue({
      data: {
        items: [agent("a1", "Mine", "dept-me"), agent("a2", "Orphan", "dept-unknown")],
        totalCount: 2,
      },
    });
    renderPage();
    expect(screen.getAllByText("Personal").length).toBeGreaterThan(0);
    expect(screen.getAllByText("No department").length).toBeGreaterThan(0);
  });

  it("renders the groups in the order the server returned them, personal first", () => {
    personalMock.data = { enabled: true, department: { id: "dept-me", name: "Ada's assistants" } };
    useAgentsMock.mockReturnValue({
      data: {
        items: [agent("a1", "Mine", "dept-me"), agent("a2", "Orphan", null)],
        totalCount: 2,
      },
    });
    const { container } = renderPage();
    const text = container.textContent ?? "";
    expect(text.indexOf("Personal")).toBeGreaterThan(-1);
    expect(text.indexOf("Personal")).toBeLessThan(text.indexOf("No department"));
  });
});

describe("pausing from the list", () => {
  const row = (over: Record<string, unknown>) => ({
    id: "agent-1",
    name: "Vera",
    role: "SDR",
    avatarColor: "#0af",
    status: "waiting_for_task",
    llm: "gpt-4",
    tools: [],
    lastRun: "2m ago",
    tasksToday: 3,
    ...over,
  });

  beforeEach(() => {
    useAgentsMock.mockReset();
    lifecycleMutate.mockReset();
    manage.value = true;
    window.localStorage.setItem("oc8-lang", "de");
  });
  afterEach(() => window.localStorage.removeItem("oc8-lang"));

  function renderDe() {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    return render(
      <LanguageProvider>
        <QueryClientProvider client={qc}>
          <AgentsPage />
        </QueryClientProvider>
      </LanguageProvider>,
    );
  }

  it("pauses a running agent from its row", () => {
    useAgentsMock.mockReturnValue({ data: { items: [row({})], totalCount: 1 } });
    renderDe();
    // Desktop row and mobile card each carry it.
    fireEvent.click(screen.getAllByRole("button", { name: "Pausieren" })[0]);
    expect(lifecycleMutate).toHaveBeenCalledWith(
      { agentId: "agent-1", action: "pause" },
      expect.anything(),
    );
  });

  it("resumes a paused agent from its row", () => {
    useAgentsMock.mockReturnValue({
      data: { items: [row({ status: "paused", paused: true })], totalCount: 1 },
    });
    renderDe();
    fireEvent.click(screen.getAllByRole("button", { name: "Fortsetzen" })[0]);
    expect(lifecycleMutate).toHaveBeenCalledWith(
      { agentId: "agent-1", action: "start" },
      expect.anything(),
    );
  });

  it("offers neither without the right to change the agent, nor on an archived one", () => {
    manage.value = false;
    useAgentsMock.mockReturnValue({ data: { items: [row({})], totalCount: 1 } });
    const { unmount } = renderDe();
    expect(screen.queryByRole("button", { name: "Pausieren" })).toBeNull();
    unmount();

    manage.value = true;
    useAgentsMock.mockReturnValue({
      data: { items: [row({ deletedAt: "2026-08-01T00:00:00Z" })], totalCount: 1 },
    });
    renderDe();
    fireEvent.click(screen.getByText(/Archivierte anzeigen/i));
    expect(screen.queryByRole("button", { name: "Pausieren" })).toBeNull();
  });
});
