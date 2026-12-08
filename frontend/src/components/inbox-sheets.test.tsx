// The notifications sheet: on a phone one sheet over the API-backed list (what
// the header's bell dropdown shows on a desktop) plus the activity feed as a
// second tab, with its own close button in the header row; on a desktop the
// activity sheet as it was.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const m = vi.hoisted(() => ({ mobile: true }));
vi.mock("@/hooks/use-mobile", () => ({ useIsMobile: () => m.mobile }));
const navigate = vi.fn();
vi.mock("@tanstack/react-router", () => ({ useNavigate: () => navigate }));
vi.mock("sonner", () => ({ toast: { error: vi.fn() } }));
vi.mock("@/lib/api", () => ({
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn() },
  retryUnlessRefused: () => false,
}));
// Stable references, like react-query's: a fresh array per render would loop.
const ACTIVITY = vi.hoisted(() => [
  {
    id: "a1",
    agentId: "ag1",
    status: "warning",
    message: "Waiting for approval",
    detail: "",
    time: "2 min ago",
  },
]);
const AGENTS = vi.hoisted(() => ({ data: { items: [{ id: "ag1", name: "Billing agent" }] } }));
const NO_DEPARTMENTS = vi.hoisted(() => ({ data: { items: [] } }));
vi.mock("@/lib/hooks", () => ({
  useActivity: () => ({ data: ACTIVITY }),
  useAgents: () => AGENTS,
  useDepartments: () => NO_DEPARTMENTS,
}));

import { NotificationsSheet } from "@/components/inbox-sheets";
import { api } from "@/lib/api";
import { LanguageProvider } from "@/lib/i18n";

const item = (id: string, read = false) => ({
  id,
  kind: "board.available",
  subjectId: "b1",
  title: { en: `Title ${id}`, de: `Titel ${id}` },
  body: { en: `Body ${id}`, de: `Text ${id}` },
  link: `/boards/${id}`,
  createdAt: new Date().toISOString(),
  read,
});

function renderSheet(onOpenChange = vi.fn()) {
  vi.mocked(api.get).mockImplementation(async (path: string) =>
    path.startsWith("/notifications/unread-count")
      ? { count: 2 }
      : { items: [item("n1"), item("n2", true)], totalCount: 2, nextCursor: null },
  );
  vi.mocked(api.post).mockResolvedValue(undefined);
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <LanguageProvider>
        <NotificationsSheet open onOpenChange={onOpenChange} onOpenApprovals={vi.fn()} />
      </LanguageProvider>
    </QueryClientProvider>,
  );
  return onOpenChange;
}

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  m.mobile = true;
});

describe("NotificationsSheet on a phone", () => {
  it("lists the API notifications, not the activity feed, first", async () => {
    renderSheet();
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("Title n1")).toBeInTheDocument();
    expect(within(dialog).queryByText("Waiting for approval")).not.toBeInTheDocument();
  });

  it("keeps the activity feed one tab away", async () => {
    renderSheet();
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("tab", { name: /Activity/ }));
    expect(within(dialog).getByText("Waiting for approval")).toBeInTheDocument();
    expect(within(dialog).queryByText("Title n1")).not.toBeInTheDocument();
  });

  it("marks everything read through the API", async () => {
    renderSheet();
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Mark all as read" }));
    await waitFor(() => expect(api.post).toHaveBeenCalledWith("/notifications/read-all"));
  });

  it("marks an item read, goes to its target and closes the sheet", async () => {
    const onOpenChange = renderSheet();
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(await within(dialog).findByText("Title n1"));
    await waitFor(() => expect(api.post).toHaveBeenCalledWith("/notifications/n1/read"));
    expect(navigate).toHaveBeenCalledWith({ href: "/boards/n1" });
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it("has exactly one close control, in the header row beside mark-all", async () => {
    const onOpenChange = renderSheet();
    const dialog = await screen.findByRole("dialog");
    const close = within(dialog).getAllByRole("button", { name: "Close" });
    expect(close).toHaveLength(1);
    const markAll = within(dialog).getByRole("button", { name: "Mark all as read" });
    expect(close[0].parentElement).toBe(markAll.parentElement);
    fireEvent.click(close[0]);
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it("speaks German", async () => {
    localStorage.setItem("oc8-lang", "de");
    renderSheet();
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByRole("button", { name: "Alle als gelesen markieren" })).toBeTruthy();
    expect(within(dialog).getByRole("button", { name: "Schließen" })).toBeTruthy();
    expect(within(dialog).getByRole("tab", { name: /Aktivität/ })).toBeTruthy();
    expect(await within(dialog).findByText("Titel n1")).toBeInTheDocument();
  });
});

describe("NotificationsSheet on a desktop", () => {
  it("stays the activity sheet, with its close button in the header row", async () => {
    m.mobile = false;
    renderSheet();
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Waiting for approval")).toBeInTheDocument();
    expect(within(dialog).queryByRole("tab")).not.toBeInTheDocument();
    expect(within(dialog).queryByText("Title n1")).not.toBeInTheDocument();
    // One close control, in the header row beside "Mark all read" (so it cannot
    // sit on top of it), not the sheet's absolute corner button.
    const close = within(dialog).getAllByRole("button", { name: "Close" });
    expect(close).toHaveLength(1);
    const markAll = within(dialog).getByRole("button", { name: "Mark all read" });
    expect(close[0].parentElement).toBe(markAll.parentElement);
    expect(close[0].className).not.toContain("absolute");
  });
});
